"""
Magento 2 REST API Client
Handles authentication, token refresh, and all API operations.
"""

import time
import frappe
import requests
from datetime import datetime, timedelta
from urllib.parse import urlparse


# Last media base URL resolved by any MagentoClient (see get_media_base_url).
MEDIA_BASE_URL_LAST_KEY = "connector:magento_media_base_url:last"


class MagentoAPIError(Exception):
    """
    Raised when a Magento call fails.

    `is_unavailable` separates "Magento is not answering properly, try later"
    (no response, 5xx, 429, refused credentials, connection not configured)
    from "Magento answered and refused this change" (other 4xx). The sync
    queue retries the first kind through an outage and counts the second
    kind against the row.
    """
    def __init__(self, message, status_code=None, response_body=None, not_configured=False):
        super().__init__(message)
        self.status_code = status_code
        self.response_body = response_body
        self.not_configured = bool(not_configured)

    @property
    def unavailable_reason(self):
        if self.not_configured:
            return "not_configured"
        code = self.status_code
        if code in (401, 403):
            return "credentials"
        if code is None or code == 429 or code >= 500:
            return "unreachable"
        return ""

    @property
    def is_unavailable(self):
        return bool(self.unavailable_reason)


class MagentoClient:
    """
    Thin wrapper around the Magento 2 REST API.
    Loads credentials from the 'Magento Settings' singleton.
    Handles token caching and auto-refresh.
    """

    MAX_RETRIES = 3
    RETRY_BACKOFF = 2  # seconds between retries

    def __init__(self):
        settings = frappe.get_single("Magento Settings")
        self.base_url = self._normalize_base_url(settings.magento_url)
        self.store_code = settings.magento_store_code or "default"
        self.use_integration_token = bool(settings.use_integration_token)

        if self.use_integration_token:
            raw_token = settings.get_password("access_token")
            self._token = self._normalize_access_token(raw_token)
            if not self._token:
                raise MagentoAPIError(
                    "Integration token mode is enabled, but no token is configured in Magento Settings.",
                    not_configured=True,
                )
        else:
            self._token = self._get_or_refresh_admin_token(settings)

        scoped_api_base = f"{self.base_url}/rest/{self.store_code}/V1"
        global_api_base = f"{self.base_url}/rest/V1"
        self.api_bases = [scoped_api_base]
        if global_api_base not in self.api_bases:
            self.api_bases.append(global_api_base)
        self.api_base = self.api_bases[0]

        self.session = requests.Session()
        self.session.headers.update({
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self._token}",
        })

    # ------------------------------------------------------------------
    # Token management
    # ------------------------------------------------------------------

    def _normalize_base_url(self, url):
        """
        Normalize the Magento base URL.
        Accepts values like:
          https://store.example.com
          https://store.example.com/
          https://store.example.com/rest
          https://store.example.com/rest/default/V1
        and always returns:
          https://store.example.com
        """
        normalized = (url or "").strip().rstrip("/")
        if not normalized:
            raise MagentoAPIError("Magento URL is not configured.", not_configured=True)

        parsed = urlparse(normalized)
        if not parsed.scheme or not parsed.netloc:
            raise MagentoAPIError(
                "Magento URL must be an absolute URL, for example: https://store.example.com",
                not_configured=True,
            )

        path = (parsed.path or "").rstrip("/")
        if path:
            segments = [seg for seg in path.split("/") if seg]
            if "rest" in segments:
                rest_idx = segments.index("rest")
                segments = segments[:rest_idx]
            path = "/" + "/".join(segments) if segments else ""

        clean = f"{parsed.scheme}://{parsed.netloc}{path}"
        return clean

    def _normalize_access_token(self, token):
        """Trim whitespace/quotes and accept tokens pasted as 'Bearer <token>'."""
        value = (token or "").strip().strip("'").strip('"')
        if value.lower().startswith("bearer "):
            value = value[7:].strip()
        return value

    def _get_or_refresh_admin_token(self, settings):
        """Return cached admin token or fetch a fresh one."""
        expiry = settings.token_expiry
        cached = settings.get_password("cached_token") if settings.cached_token else None

        if cached and expiry:
            if isinstance(expiry, str):
                expiry = datetime.strptime(expiry, "%Y-%m-%d %H:%M:%S.%f")
            if expiry > datetime.now() + timedelta(minutes=5):
                return cached

        url = f"{self.base_url}/rest/V1/integration/admin/token"
        try:
            resp = requests.post(
                url,
                json={
                    "username": settings.admin_username,
                    "password": settings.get_password("admin_password"),
                },
                timeout=30,
            )
        except requests.RequestException as e:
            raise MagentoAPIError(f"Could not reach Magento to obtain an admin token: {e}")
        if resp.status_code != 200:
            raise MagentoAPIError(
                f"Failed to obtain admin token: {resp.text}",
                resp.status_code,
                resp.text,
            )
        token = resp.json()

        expiry_dt = datetime.now() + timedelta(hours=4)
        frappe.db.set_single_value("Magento Settings", "cached_token", token)
        frappe.db.set_single_value("Magento Settings", "token_expiry", expiry_dt)
        frappe.db.commit()
        return token

    # ------------------------------------------------------------------
    # HTTP helpers
    # ------------------------------------------------------------------

    def _request(
        self, method, endpoint, data=None, params=None, timeout=None,
        prefer_global=False, retry_on_error=True,
    ):
        """
        Execute an HTTP request with retry on rate-limit (429) and timeouts.

        Default (connect, read) timeout is kept short (10s / 45s) so a single
        slow/hanging Magento response can never eat up the caller's whole job
        budget — with MAX_RETRIES=3 the worst case for one call is well under
        three minutes, instead of the ~6+ minutes a 120s read timeout allowed.
        Callers doing something legitimately slower (e.g. bulk order pulls)
        pass their own `timeout=` override.

        `prefer_global=True` tries /rest/V1 before /rest/{store}/V1 — for
        resources that are not store-scoped (attribute sets, EAV metadata),
        so a wrong store code cannot hide them.

        `retry_on_error=False` makes one attempt per base on a timeout or
        connection error. Used for writes that are not safe to repeat (order
        comments): a timeout after Magento saved would otherwise post twice.
        """
        req_timeout = timeout or (10, 45)  # (connect_timeout, read_timeout)
        last_error = None
        api_bases = list(reversed(self.api_bases)) if prefer_global else self.api_bases

        for api_base in api_bases:
            self.api_base = api_base
            url = f"{api_base}{endpoint}"

            for attempt in range(1, self.MAX_RETRIES + 1):
                try:
                    resp = self.session.request(
                        method,
                        url,
                        json=data,
                        params=params,
                        timeout=req_timeout,
                    )
                    if resp.status_code == 429:
                        wait = self.RETRY_BACKOFF ** attempt
                        frappe.logger("connector").warning(
                            f"Rate limited by Magento. Waiting {wait}s (attempt {attempt}/{self.MAX_RETRIES})"
                        )
                        time.sleep(wait)
                        continue
                    if resp.status_code >= 400:
                        err = MagentoAPIError(
                            f"Magento API error [{resp.status_code}] via {api_base}: {resp.text}",
                            resp.status_code,
                            resp.text,
                        )
                        last_error = err
                        break
                    return resp.json() if resp.text else {}
                except requests.RequestException as e:
                    if attempt == self.MAX_RETRIES or not retry_on_error:
                        last_error = MagentoAPIError(
                            f"Request failed after {attempt} attempt(s) via {api_base}: {e}"
                        )
                        break
                    else:
                        time.sleep(self.RETRY_BACKOFF ** attempt)
                        continue

            # If we got a hard non-recoverable auth error, try next base once.
            if isinstance(last_error, MagentoAPIError) and last_error.status_code in (401, 403):
                continue

            # For other hard API errors (4xx/5xx), do not hide with additional fallbacks.
            if last_error:
                raise last_error

        if last_error:
            raise last_error
        raise MagentoAPIError("Magento API request failed for an unknown reason.")

    def get(self, endpoint, params=None, timeout=None, prefer_global=False):
        return self._request(
            "GET", endpoint, params=params, timeout=timeout, prefer_global=prefer_global
        )

    def post(self, endpoint, data=None, retry_on_error=True):
        return self._request("POST", endpoint, data=data, retry_on_error=retry_on_error)

    def ping(self):
        """
        One cheap read (the Catalog check Test Connection uses) to see whether
        Magento answers. Raises MagentoAPIError when it does not.
        """
        self._request(
            "GET",
            "/products",
            params={"searchCriteria[pageSize]": 1},
            timeout=(5, 10),
            retry_on_error=False,
        )

    def put(self, endpoint, data=None):
        return self._request("PUT", endpoint, data=data)

    def delete(self, endpoint):
        return self._request("DELETE", endpoint)

    # ------------------------------------------------------------------
    # Products
    # ------------------------------------------------------------------

    def get_product(self, sku):
        """GET /V1/products/{sku}"""
        return self.get(f"/products/{requests.utils.quote(sku, safe='')}")

    def create_product(self, payload):
        """POST /V1/products — returns created product dict."""
        return self.post("/products", data={"product": payload})

    def update_product(self, sku, payload):
        """PUT /V1/products/{sku} — returns updated product dict."""
        return self.put(
            f"/products/{requests.utils.quote(sku, safe='')}",
            data={"product": payload},
        )

    def update_product_global_scope(self, sku, payload, strict=False):
        """
        PUT /rest/all/V1/products/{sku} — update attributes in the 'all' store scope.

        In Magento, 'name' (and other store-view-scoped attributes) are NOT updated
        globally when you PUT to a specific store code endpoint (e.g. /rest/default/).
        Sending the same payload to /rest/all/ ensures the change is applied across
        all store views. Price is a global attribute and does not need this.

        strict=True raises MagentoAPIError on failure (the sync queue keeps the
        row); otherwise failures are only logged.
        """
        url = f"{self.base_url}/rest/all/V1/products/{requests.utils.quote(sku, safe='')}"
        try:
            resp = self.session.request(
                "PUT",
                url,
                json={"product": payload},
                timeout=60,
            )
        except requests.RequestException as e:
            frappe.logger("connector").warning(
                f"Global-scope product update request failed for {sku}: {e}"
            )
            if strict:
                raise MagentoAPIError(f"Global-scope product update failed for {sku}: {e}")
            return
        if resp.status_code >= 400:
            frappe.logger("connector").warning(
                f"Global-scope product update [{resp.status_code}] for {sku}: {resp.text[:300]}"
            )
            if strict:
                raise MagentoAPIError(
                    f"Global-scope product update [{resp.status_code}] for {sku}: {resp.text[:300]}",
                    resp.status_code,
                    resp.text,
                )

    def update_stock(self, sku, qty):
        """
        PUT /V1/products/{sku}/stockItems/1
        Sets qty and is_in_stock based on qty > 0.
        """
        qty = max(0, float(qty))
        return self.put(
            f"/products/{requests.utils.quote(sku, safe='')}/stockItems/1",
            data={
                "stockItem": {
                    "qty": qty,
                    "is_in_stock": qty > 0,
                    "manage_stock": True,
                }
            },
        )

    def product_exists(self, sku):
        """Return True if the product SKU exists in Magento."""
        try:
            self.get_product(sku)
            return True
        except MagentoAPIError as e:
            if e.status_code == 404:
                return False
            raise

    def delete_product(self, sku):
        """DELETE /V1/products/{sku} — remove product from Magento (if API supports it)."""
        self._request("DELETE", f"/products/{requests.utils.quote(sku, safe='')}")

    # ------------------------------------------------------------------
    # Configurable products (template = parent, variants = children)
    # ------------------------------------------------------------------

    def add_child_to_configurable(self, parent_sku, child_sku):
        """
        Link a simple product (variant) to a configurable product.
        POST /V1/configurable-products/{parentSku}/child
        """
        self.post(
            f"/configurable-products/{requests.utils.quote(parent_sku, safe='')}/child",
            data={"childSku": child_sku},
        )

    def get_configurable_children(self, parent_sku):
        """
        GET /V1/configurable-products/{parentSku}/children
        Returns list of child product dicts (each has 'sku' etc.).
        """
        try:
            result = self.get(
                f"/configurable-products/{requests.utils.quote(parent_sku, safe='')}/children"
            )
            return result if isinstance(result, list) else []
        except MagentoAPIError as e:
            if e.status_code == 404:
                return []
            raise

    # ------------------------------------------------------------------
    # Product media
    # ------------------------------------------------------------------

    def get_product_media(self, sku):
        """GET /V1/products/{sku}/media — returns list of media entries."""
        return self.get(f"/products/{requests.utils.quote(sku, safe='')}/media")

    MEDIA_BASE_URL_CACHE_TTL = 6 * 60 * 60  # seconds

    def _media_base_url_cache_key(self):
        return f"connector:magento_media_base_url:{self.base_url}:{self.store_code}"

    def get_media_base_url(self):
        """
        Return Magento's media base URL (always ending in "/"), e.g.
        "https://cdn.example.com/media/".

        Product image URLs used to be built as {magento_url}/media/..., which
        is wrong when media is served from a CDN / cloud storage bucket (the
        store runs a CloudStorage module). Magento publishes the real base in
        GET /V1/store/storeConfigs: prefer secure_base_media_url, then
        base_media_url, from the entry matching our store code (else the
        first). Cached in frappe.cache for 6 hours. Returns None when the call
        fails or no URL is published; callers fall back to {magento_url}/media/.
        """
        key = self._media_base_url_cache_key()
        try:
            cached = frappe.cache().get_value(key)
        except Exception:
            cached = None
        if cached:
            return cached

        try:
            configs = self.get("/store/storeConfigs")
        except Exception as e:
            frappe.logger("connector").warning(f"get_media_base_url: storeConfigs failed: {e}")
            return None
        if isinstance(configs, dict):
            configs = [configs]
        if not isinstance(configs, list):
            return None
        configs = [c for c in configs if isinstance(c, dict)]
        if not configs:
            return None
        entry = next((c for c in configs if c.get("code") == self.store_code), configs[0])
        url = (entry.get("secure_base_media_url") or entry.get("base_media_url") or "").strip()
        if not url:
            return None
        url = url.rstrip("/") + "/"
        try:
            frappe.cache().set_value(key, url, expires_in_sec=self.MEDIA_BASE_URL_CACHE_TTL)
            # Also remember it under a store-agnostic key so helpers without a
            # client (e.g. image URL building) can use it without an API call.
            frappe.cache().set_value(
                MEDIA_BASE_URL_LAST_KEY, url, expires_in_sec=self.MEDIA_BASE_URL_CACHE_TTL
            )
        except Exception:
            pass
        return url

    # ------------------------------------------------------------------
    # Orders
    # ------------------------------------------------------------------

    def get_orders(self, updated_after=None, page=1, page_size=20):
        """
        GET /V1/orders with optional updated_at filter.
        Uses a longer timeout (5 min) because the orders endpoint is
        heavy on large Magento catalogs.
        """
        params = {
            "searchCriteria[pageSize]": page_size,
            "searchCriteria[currentPage]": page,
            "searchCriteria[sortOrders][0][field]": "updated_at",
            "searchCriteria[sortOrders][0][direction]": "ASC",
        }
        if updated_after:
            if isinstance(updated_after, datetime):
                updated_after = updated_after.strftime("%Y-%m-%d %H:%M:%S")
            elif isinstance(updated_after, str):
                # Strip microseconds / timezone suffix — Magento expects YYYY-MM-DD HH:MM:SS
                updated_after = updated_after.split(".")[0].split("+")[0].strip()
            params["searchCriteria[filterGroups][0][filters][0][field]"] = "updated_at"
            params["searchCriteria[filterGroups][0][filters][0][value]"] = updated_after
            params["searchCriteria[filterGroups][0][filters][0][conditionType]"] = "gt"

        result = self.get("/orders", params=params, timeout=(15, 300))
        return result.get("items", [])

    def get_all_new_orders(self, updated_after=None):
        """Paginate through all orders updated after the given datetime."""
        all_orders = []
        page = 1
        page_size = 20
        while True:
            batch = self.get_orders(updated_after=updated_after, page=page, page_size=page_size)
            if not batch:
                break
            all_orders.extend(batch)
            if len(batch) < page_size:
                break
            page += 1
        return all_orders

    def update_order_status(self, order_id, status, comment="", notify_customer=False):
        """
        Change the Magento order status and record an informational comment.

        Primary path — custom Kitabu_ErpNextConnector endpoint:
          POST /V1/erpnext/order/{id}/status
          Uses Magento's internal OrderRepository to set state + status and
          append a history comment in one atomic operation.  This bypasses
          the standard comments-endpoint validation that requires the target
          status to already be in the order's history.
          ACL: Kitabu_ErpNextConnector::order_status

        Fallback — standard comments endpoint (informational comment only):
          POST /V1/orders/{id}/comments  (no status change)
          Used when the custom endpoint is unavailable (e.g. module not yet deployed).
        """
        logger = frappe.logger("connector")

        # Some Magento setups only move pending -> processing after an invoice
        # is created. Try that first when processing is requested.
        if status == "processing":
            self.ensure_invoice_for_processing(order_id)

        # ── Primary: custom endpoint ───────────────────────────────────────
        try:
            result = self.post(
                f"/erpnext/order/{int(order_id)}/status",
                data={
                    "status":         status,
                    "comment":        comment,
                    "notifyCustomer": False,
                },
                retry_on_error=False,
            )
            logger.info(
                f"update_order_status: custom endpoint succeeded for "
                f"order {order_id} → {status}"
            )
            return result
        except MagentoAPIError as exc:
            # Only a missing endpoint falls back. Any other failure may have
            # saved the comment already (timeout, 5xx after commit), so posting
            # it again through the comments endpoint would duplicate it.
            if exc.status_code != 404:
                raise
            logger.warning(
                f"update_order_status: custom endpoint not found (HTTP 404) for "
                f"order {order_id}. Is the Kitabu_ErpNextConnector Magento module "
                f"deployed and the 'order_status' ACL resource granted to the "
                f"integration token? Falling back to informational comment."
            )

        # ── Fallback: standard comments endpoint (no status change) ────────
        logger.info(
            f"update_order_status: posting informational comment (no status change) "
            f"for order {order_id}"
        )
        return self.post(
            f"/orders/{int(order_id)}/comments",
            data={
                "statusHistory": {
                    "comment":              comment,
                    "is_customer_notified": 1 if notify_customer else 0,
                    "is_visible_on_front":  0,
                    # Deliberately omitting "status" — the standard endpoint
                    # rejects any status not already in the order's history.
                }
            },
            retry_on_error=False,
        )

    def add_order_comment(self, order_id, comment, notify_customer=False):
        """
        POST /V1/orders/{id}/comments — informational history comment only.
        Never changes the order status and never creates an invoice.
        """
        return self.post(
            f"/orders/{int(order_id)}/comments",
            data={
                "statusHistory": {
                    "comment":              comment,
                    "is_customer_notified": 1 if notify_customer else 0,
                    "is_visible_on_front":  0,
                }
            },
            retry_on_error=False,
        )

    @staticmethod
    def order_has_comment(order, comment):
        """True when the Magento order's history already holds this exact comment."""
        wanted = (comment or "").strip()
        if not wanted:
            return False
        for entry in (order or {}).get("status_histories") or []:
            if ((entry or {}).get("comment") or "").strip() == wanted:
                return True
        return False

    def _invoiceable_items_from_order(self, order):
        """
        Build an invoice payload from order rows that still have qty_to_invoice > 0.
        """
        items = []
        for row in (order.get("items") or []):
            try:
                order_item_id = int(row.get("item_id") or 0)
            except (TypeError, ValueError):
                order_item_id = 0
            if not order_item_id:
                continue

            if bool(row.get("is_dummy")):
                continue

            product_type = (row.get("product_type") or "").strip().lower()
            if product_type in ("configurable", "bundle"):
                continue

            try:
                qty_to_invoice = float(row.get("qty_to_invoice") or 0)
            except (TypeError, ValueError):
                qty_to_invoice = 0.0

            if qty_to_invoice <= 0:
                continue

            items.append(
                {
                    "order_item_id": order_item_id,
                    "qty": qty_to_invoice,
                }
            )
        return items

    def ensure_invoice_for_processing(self, order_id, notify=False):
        """
        Attempt to create a Magento invoice so pending orders can move to processing.
        This is best-effort and never raises on business-rule failures.
        """
        logger = frappe.logger("connector")
        try:
            order = self.get_order(int(order_id))
        except MagentoAPIError as exc:
            logger.warning(
                f"ensure_invoice_for_processing: cannot load order {order_id} "
                f"(HTTP {exc.status_code}): {exc}"
            )
            return None

        status = (order.get("status") or "").strip().lower()
        if status in ("processing", "complete", "closed", "canceled"):
            logger.info(
                f"ensure_invoice_for_processing: order {order_id} already in "
                f"terminal/processed status '{status}', skipping invoice."
            )
            return None

        items = self._invoiceable_items_from_order(order)
        if not items:
            logger.info(
                f"ensure_invoice_for_processing: no invoiceable items for order {order_id}."
            )
            return None

        try:
            invoice_id = self.create_invoice(
                int(order_id),
                items=items,
                capture=False,
                notify=notify,
            )
            logger.info(
                f"ensure_invoice_for_processing: created invoice {invoice_id!r} "
                f"for order {order_id}."
            )
            return invoice_id
        except MagentoAPIError as exc:
            body = (exc.response_body or "").lower()
            expected_business_failures = (
                "does not allow an invoice",
                "can not be invoiced",
                "cannot create an invoice",
                "the invoice can't be created",
                "the order does not allow",
            )
            if any(msg in body for msg in expected_business_failures):
                logger.info(
                    f"ensure_invoice_for_processing: invoice not created for order "
                    f"{order_id} due to business rule: {exc}"
                )
                return None
            logger.warning(
                f"ensure_invoice_for_processing: invoice API failed for order "
                f"{order_id} (HTTP {exc.status_code}): {exc}"
            )
            return None

    def update_order_entity_status(self, order_id, status):
        """
        Directly set a Magento order's state + status via the custom
        Kitabu_ErpNextConnector REST endpoint.
        Used by the diagnostic test tool in Magento Settings.
        """
        return self.post(
            f"/erpnext/order/{int(order_id)}/status",
            data={
                "status":         status,
                "comment":        "",
                "notifyCustomer": False,
            },
        )

    def cancel_order(self, order_id):
        """POST /V1/orders/{id}/cancel"""
        return self.post(f"/orders/{order_id}/cancel", retry_on_error=False)

    def get_order(self, order_id):
        """GET /V1/orders/{id} — returns full order dict including items."""
        return self.get(f"/orders/{order_id}")

    def create_shipment(self, order_id, items, tracks=None, notify=True):
        """
        POST /V1/order/{orderId}/ship — create a Magento shipment.

        items  : [{"order_item_id": int, "qty": float}, ...]
        tracks : [{"track_number": str, "title": str, "carrier_code": str}, ...]
        Returns the new Magento shipment_id (int) on success.

        Note: uses /order/ (singular) not /orders/ — this is the Magento fulfillment path.
        """
        body = {"items": items, "notify": 1 if notify else 0}
        if tracks:
            body["tracks"] = tracks
        return self.post(f"/order/{order_id}/ship", data=body)

    def create_invoice(self, order_id, items, capture=False, notify=False):
        """
        POST /V1/order/{orderId}/invoice — create a Magento invoice.

        items   : [{"order_item_id": int, "qty": float}, ...]
        capture : set True to capture payment online.
        Returns the new Magento invoice_id (int) on success.
        """
        return self.post(
            f"/order/{order_id}/invoice",
            data={
                "items": items,
                "capture": capture,
                "notify": 1 if notify else 0,
            },
        )

    # ------------------------------------------------------------------
    # Customers
    # ------------------------------------------------------------------

    def get_customer(self, customer_id):
        """GET /V1/customers/{id}"""
        return self.get(f"/customers/{customer_id}")

    # ------------------------------------------------------------------
    # Attribute sets, categories, product attributes (for Item form options)
    # ------------------------------------------------------------------

    ATTRIBUTE_SET_PAGE_SIZE = 200
    ATTRIBUTE_SET_MAX_PAGES = 20

    def get_attribute_sets(self):
        """
        Return the catalog_product attribute sets as a list of
        {attribute_set_id, attribute_set_name}, sorted by name.

        Tries GET /products/attribute-sets/sets/list, then the generic
        /eav/attribute-sets/list filtered to catalog_product. Both need the
        integration ACL resource Magento_Catalog::sets
        (Stores > Attributes > Attribute Set).

        Raises MagentoAPIError when every endpoint fails, so callers can show
        the real reason (usually a missing ACL resource) instead of an empty
        list. An empty list means Magento answered but returned no sets.
        """
        eav_filter = {
            "searchCriteria[filterGroups][0][filters][0][field]": "entity_type_code",
            "searchCriteria[filterGroups][0][filters][0][value]": "catalog_product",
            "searchCriteria[filterGroups][0][filters][0][conditionType]": "eq",
        }
        attempts = (
            ("/products/attribute-sets/sets/list", {}),
            ("/eav/attribute-sets/list", eav_filter),
        )

        errors = []
        for endpoint, extra_params in attempts:
            try:
                items = self._get_all_attribute_set_pages(endpoint, extra_params)
            except MagentoAPIError as e:
                errors.append(e)
                continue
            if items:
                return sorted(items, key=lambda s: s["attribute_set_name"].lower())

        if errors and len(errors) == len(attempts):
            # Prefer an auth/ACL failure: it is the actionable one.
            auth_errors = [e for e in errors if e.status_code in (401, 403)]
            raise (auth_errors or errors)[0]
        return []

    def _get_all_attribute_set_pages(self, endpoint, extra_params):
        """Page through an attribute-set list endpoint and parse every page."""
        out, seen = [], set()
        for page in range(1, self.ATTRIBUTE_SET_MAX_PAGES + 1):
            params = {
                "searchCriteria[pageSize]": self.ATTRIBUTE_SET_PAGE_SIZE,
                "searchCriteria[currentPage]": page,
                **extra_params,
            }
            result = self.get(endpoint, params=params, prefer_global=True)
            batch = self._parse_attribute_sets_response(result)
            new = [s for s in batch if s["attribute_set_id"] not in seen]
            seen.update(s["attribute_set_id"] for s in new)
            out.extend(new)

            total = result.get("total_count") if isinstance(result, dict) else None
            # Magento returns the last page again when currentPage overshoots,
            # so stop on a short page, no new ids, or the reported total.
            if len(batch) < self.ATTRIBUTE_SET_PAGE_SIZE or not new:
                break
            if total is not None and len(out) >= int(total):
                break
        return out

    def _parse_attribute_sets_response(self, result):
        """Parse Magento attribute sets list from various response shapes."""
        if not result:
            return []
        items = result.get("items", result) if isinstance(result, dict) else result
        if not isinstance(items, list):
            items = [items] if items else []
        out = []
        for x in items:
            if not isinstance(x, dict):
                continue
            try:
                aid = x.get("attribute_set_id")
                if aid is None:
                    continue
                name = x.get("attribute_set_name") or x.get("name") or str(aid)
                if isinstance(name, str):
                    name = name[:255]
                else:
                    name = str(aid)
                out.append({"attribute_set_id": int(aid), "attribute_set_name": name})
            except (TypeError, ValueError):
                continue
        return out

    def _flatten_category_tree(self, node, path_prefix=""):
        """Recursively flatten a category node with children_data into a list."""
        out = []
        if not isinstance(node, dict):
            return out
        name = node.get("name", str(node.get("id", "")))
        path = path_prefix + name
        out.append({
            "id": int(node.get("id", 0)),
            "name": name,
            "path": path,
            "level": int(node.get("level", 0)),
        })
        for child in node.get("children_data", []) or []:
            out.extend(self._flatten_category_tree(child, path + " > "))
        return out

    CATEGORY_PAGE_SIZE = 500
    CATEGORY_MAX_PAGES = 50

    def get_categories(self):
        """
        GET category tree and return flat list of {id, name, path} for dropdowns.
        Uses /V1/categories/list or flattens tree from /V1/categories.

        /categories/list is paged: a single 500-row request silently truncated
        large catalogs, so walk currentPage until a short page, the reported
        total_count, a page with no new ids (Magento repeats the last page
        when currentPage overshoots) or the page cap.
        """
        out = []
        seen = set()
        for page in range(1, self.CATEGORY_MAX_PAGES + 1):
            try:
                params = {
                    "searchCriteria[pageSize]": self.CATEGORY_PAGE_SIZE,
                    "searchCriteria[currentPage]": page,
                }
                result = self.get("/categories/list", params=params)
            except MagentoAPIError:
                # Page 1 failing leaves `out` empty → fall back to the tree;
                # a later failure keeps the pages already fetched.
                break
            if result is None:
                break
            items = result.get("items", result) if isinstance(result, dict) else result
            if not isinstance(items, list):
                items = [items] if items else []
            new_rows = 0
            for x in items:
                if not isinstance(x, dict):
                    continue
                cid = int(x.get("id", 0))
                if cid in seen:
                    continue
                seen.add(cid)
                new_rows += 1
                out.append({
                    "id": cid,
                    "name": x.get("name", str(x.get("id", ""))),
                    "path": x.get("path", ""),
                    "level": int(x.get("level", 0)),
                })
            total = result.get("total_count") if isinstance(result, dict) else None
            if len(items) < self.CATEGORY_PAGE_SIZE or not new_rows:
                break
            if total is not None and len(out) >= int(total):
                break
        if out:
            return out
        try:
            result = self.get("/categories")
            if isinstance(result, dict) and result.get("id") is not None:
                return self._flatten_category_tree(result)
            return self._flatten_category_tree(result) if result else []
        except MagentoAPIError:
            return []

    def get_product_attributes(self):
        """
        GET product attribute codes (for custom attributes dropdown).
        Returns list of dicts with attribute_code, frontend_label.
        """
        params = {"searchCriteria[pageSize]": 500}
        try:
            result = self.get("/products/attributes", params=params)
        except MagentoAPIError:
            return []
        items = result.get("items", result) if isinstance(result, dict) else result
        if not isinstance(items, list):
            items = [items] if items else []
        return [
            {
                "attribute_code": x.get("attribute_code", ""),
                "frontend_label": x.get("default_frontend_label", "") or x.get("attribute_code", ""),
            }
            for x in items
            if x.get("attribute_code")
        ]

    # ------------------------------------------------------------------
    # Product attributes (EAV) — create/map + additive-only options
    # ------------------------------------------------------------------

    def get_attribute(self, attribute_code):
        """GET /V1/products/attributes/{attributeCode} — full attribute definition."""
        return self.get(f"/products/attributes/{requests.utils.quote(attribute_code, safe='')}")

    def attribute_exists(self, attribute_code):
        """Return True if a Magento product attribute with this code exists."""
        try:
            self.get_attribute(attribute_code)
            return True
        except MagentoAPIError as e:
            if e.status_code == 404:
                return False
            raise

    def create_attribute(self, payload):
        """
        POST /V1/products/attributes — create a new EAV product attribute.
        `payload` may include an initial "options" list (each {"label": ...})
        so the attribute is created with its full option set in one call.
        """
        return self.post("/products/attributes", data={"attribute": payload})

    def get_attribute_options(self, attribute_code):
        """
        GET /V1/products/attributes/{attributeCode}/options
        Returns the full list of {label, value, ...} options already defined
        in Magento for this attribute (read-only — does not modify anything).
        """
        result = self.get(f"/products/attributes/{requests.utils.quote(attribute_code, safe='')}/options")
        return result if isinstance(result, list) else []

    def add_attribute_option(self, attribute_code, label, sort_order=0):
        """
        POST /V1/products/attributes/{attributeCode}/options — add ONE new option.
        This call is purely additive: Magento's options endpoint only ever adds
        a new option here and never removes or edits any existing one.
        """
        return self.post(
            f"/products/attributes/{requests.utils.quote(attribute_code, safe='')}/options",
            data={"option": {"label": label, "sort_order": sort_order}},
        )

    def get_attribute_set_groups(self, attribute_set_id):
        """GET /V1/products/attribute-sets/{attributeSetId}/groups"""
        try:
            result = self.get(f"/products/attribute-sets/{int(attribute_set_id)}/groups")
        except MagentoAPIError:
            return []
        return result if isinstance(result, list) else []

    def add_attribute_to_set(self, attribute_set_id, attribute_group_id, attribute_code, sort_order=0):
        """
        POST /V1/products/attribute-sets/attributes — assign an existing attribute
        to an attribute set + group so it becomes usable/selectable on products in
        that set. Additive only: this never removes the attribute from any other
        set or group it's already assigned to. Magento returns a 400 if the
        attribute is already assigned to this set — callers should treat that as
        a no-op success rather than a failure.
        """
        return self.post(
            "/products/attribute-sets/attributes",
            data={
                "attributeSetId": int(attribute_set_id),
                "attributeGroupId": int(attribute_group_id),
                "attributeCode": attribute_code,
                "sortOrder": sort_order,
            },
        )
