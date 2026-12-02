"""
Product Sync: ERPNext Item → Magento Product

Every change goes through the Magento Sync Queue (connector/sync/sync_queue.py);
the queue worker calls the handlers registered at the bottom of this file.

Rows are added by:
  - Item.after_insert / Item.on_update  (push, disable, or remove; one row per item)
  - Item Price changes on the Magento price list  (push)
  - Item.on_trash                       (remove, with the old Magento id/SKU)
  - tasks.full_product_sync()           (hourly: never synced / Pending / Failed /
                                         edited since last sync — also "Sync All Products Now")
  - tasks.cleanup_disabled_products()   (every 30 min: disabled Items still mapped)

Disabled Items are never pushed. If an Item is disabled after being synced,
its Magento product is deleted. Re-enabling the Item re-creates the product
on the next push.

Handlers raise on any Magento failure; the queue worker decides whether it
was an outage (retry, nothing counted) or a rejection (retry twice, then
Needs Attention). A push only counts as done when the all-store-views update
and the variant link also worked.
"""

import frappe
from connector.api.magento_client import MagentoClient, MagentoAPIError
from connector.security.permissions import require_item_write
from connector.utils import is_magento_enabled, is_magento_sync_enabled
from connector.sync.sync_queue import (
    drop_tasks,
    enqueue_scheduled_bulk,
    enqueue_task,
    kick_worker,
)
from connector.sync.queue_worker import (
    TaskDeferred,
    TaskNoLongerApplies,
    register_handler,
)
from connector.connector.doctype.magento_product_map.magento_product_map import (
    get_magento_product_id,
    upsert_map,
    delete_map,
)
from connector.connector.doctype.magento_sync_log.magento_sync_log import (
    create_log,
)

# Disabled Items handed to the queue per cleanup run.
BATCH_SIZE = 20


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def product_key(item_code):
    """Queue replace key shared by push, disable and remove: newest wins."""
    return f"product:{item_code}"


def stock_key(item_code):
    return f"stock:{item_code}"


_TASK_BY_MODE = {
    "push": "Product Push",
    "disable": "Product Disable",
    "remove": "Product Remove",
}


def _enqueue_product_sync(item_code, mode, details=None):
    """
    Queue a product push, Magento disable, or removal. The row is written in
    the caller's transaction and sent by the queue worker after commit, so a
    save never waits on Magento and a rolled-back save leaves no row.
    """
    task_type = _TASK_BY_MODE.get(mode)
    if not task_type:
        return
    is_template = False
    if mode == "push":
        is_template = bool(frappe.db.get_value("Item", item_code, "has_variants"))
    else:
        # Stock for a product about to be disabled/removed is moot.
        drop_tasks([stock_key(item_code)])
    enqueue_task(
        task_type,
        "Item",
        item_code,
        replace_key=product_key(item_code),
        details=details,
        is_template=is_template,
    )


def _has_magento_map(item_code):
    return bool(frappe.db.exists("Magento Product Map", item_code))


# Kept as module-level names: tests patch them by name.
_is_magento_enabled = is_magento_enabled
_is_sync_enabled = is_magento_sync_enabled


# "Item Groups to Sync" row → sync_mode values (Magento Item Group doctype).
SYNC_MODE_ALL = "All Items"
SYNC_MODE_SELECTED = "Selected Items Only"


class MagentoSyncScope:
    """
    Snapshot of which Items may be pushed to Magento, read once from Magento
    Settings and reused for a whole call path (a hook, a batch, a scan) so the
    single doc isn't re-fetched per item.

    Rules (sync_to_magento / disabled are checked separately by callers):
      - empty "Item Groups to Sync" table → every group is allowed;
      - group row with sync_mode "All Items" → every item in that group;
      - group row with "Selected Items Only" → only items listed in the
        "Selected Items" table. Needed because sync_to_magento defaults to 1
        on every Item, so it cannot be used to curate groups full of
        duplicates.
    """

    def __init__(self, settings=None):
        settings = settings or frappe.get_single("Magento Settings")
        # getattr (not .get) so MagicMock settings in tests behave like docs.
        group_rows = getattr(settings, "magento_item_groups", None) or []
        self.allowed_groups = set()
        self.selected_only_groups = set()
        for row in group_rows:
            group = getattr(row, "item_group", None)
            if not group:
                continue
            self.allowed_groups.add(group)
            if getattr(row, "sync_mode", None) == SYNC_MODE_SELECTED:
                self.selected_only_groups.add(group)

        self.selected_items = set()
        if self.selected_only_groups:
            for row in getattr(settings, "magento_selected_items", None) or []:
                code = getattr(row, "item_code", None)
                if isinstance(code, str) and code:
                    self.selected_items.add(code)

    @property
    def all_mode_groups(self):
        return self.allowed_groups - self.selected_only_groups

    def allows(self, item_group, item_code):
        if not self.allowed_groups:
            return True
        if item_group not in self.allowed_groups:
            return False
        if item_group in self.selected_only_groups:
            return item_code in self.selected_items
        return True

    def item_query(self, base_filters):
        """
        Return (filters, or_filters) for frappe.get_all("Item", ...) that
        select only eligible Items, or None when nothing can be eligible.

        The item_group IN (...) filter keeps every allowed group; when some
        groups are "Selected Items Only", or_filters then narrows to
        (item in an "All Items" group) OR (item is hand-picked). A picked item
        must still sit in an allowed group, so one moved to a group that is
        not in the table stops syncing.
        """
        filters = dict(base_filters)
        if not self.allowed_groups:
            return filters, None
        filters["item_group"] = ["in", sorted(self.allowed_groups)]
        if not self.selected_only_groups:
            return filters, None

        or_filters = []
        if self.all_mode_groups:
            or_filters.append(["item_group", "in", sorted(self.all_mode_groups)])
        if self.selected_items:
            or_filters.append(["item_code", "in", sorted(self.selected_items)])
        if not or_filters:
            return None
        return filters, or_filters


def get_sync_scope():
    """Fresh MagentoSyncScope (one Magento Settings read)."""
    return MagentoSyncScope()


def is_item_eligible_for_magento(item_group, item_code, scope=None):
    """
    Single answer to "may this Item's group/selection be pushed to Magento?".
    Pass a scope from get_sync_scope() when checking many items.
    """
    return (scope or get_sync_scope()).allows(item_group, item_code)


def get_eligible_item_rows(base_filters, fields, scope=None, **kwargs):
    """frappe.get_all("Item") restricted to items eligible for Magento."""
    query = (scope or get_sync_scope()).item_query(base_filters)
    if query is None:
        return []
    filters, or_filters = query
    if or_filters:
        kwargs["or_filters"] = or_filters
    return frappe.get_all("Item", filters=filters, fields=fields, **kwargs)


def _get_allowed_item_groups():
    return get_sync_scope().allowed_groups


def _is_item_group_allowed(item_group, item_code=None):
    """Back-compat wrapper; prefer is_item_eligible_for_magento()."""
    return is_item_eligible_for_magento(item_group, item_code)


def _get_item_price(item_code, price_list):
    price = frappe.db.get_value(
        "Item Price",
        {"item_code": item_code, "price_list": price_list, "selling": 1},
        "price_list_rate",
    )
    return float(price) if price else 0.0


def _get_attribute_set_for_item_group(item_group):
    """
    Return Magento attribute_set_id for the given Item Group from Magento Settings.
    Falls back to 4 (Magento default) if not configured.
    """
    settings = frappe.get_single("Magento Settings")
    for row in settings.magento_item_groups or []:
        if row.item_group == item_group and row.get("attribute_set_id"):
            try:
                return int(row.attribute_set_id)
            except (TypeError, ValueError):
                pass
    return 4


def _get_variant_attributes(item_code):
    """
    Return list of {attribute_code, value} for an Item variant from Item Variant Attribute.

    attribute_code is resolved from the Magento Attribute Mapping for the ERPNext
    Item Attribute (e.g. "Size" -> "size") when one exists, so it matches the
    actual Magento attribute created/mapped via the attribute sync tool. Falls
    back to a naive slug (lowercase, spaces to underscores) for attributes that
    haven't been mapped yet, so pushes don't fail outright — map the attribute
    in Magento Settings to get the real, usable configurable option.
    """
    if not frappe.db.table_exists("Item Variant Attribute"):
        return []
    rows = frappe.get_all(
        "Item Variant Attribute",
        filters={"parent": item_code},
        fields=["attribute", "attribute_value"],
    )
    out = []
    for row in rows:
        item_attribute = (row.get("attribute") or "").strip()
        if not item_attribute:
            continue
        code = _resolve_magento_attribute_code(item_attribute)
        if not code:
            continue
        value = (row.get("attribute_value") or "").strip()
        out.append({"attribute_code": code, "value": value or ""})
    return out


def _resolve_magento_attribute_code(item_attribute):
    """
    Return the mapped Magento attribute_code for an ERPNext Item Attribute
    (via Magento Attribute Mapping), or a naive slug fallback if it hasn't
    been mapped/created in Magento yet.
    """
    from connector.connector.doctype.magento_attribute_mapping.magento_attribute_mapping import (
        get_magento_attribute_code,
    )

    mapped_code = get_magento_attribute_code(item_attribute)
    if mapped_code:
        return mapped_code
    return item_attribute.strip().lower().replace(" ", "_")


def _build_product_payload(doc):
    """
    Convert an ERPNext Item doc into the payload for CREATING a Magento product.
    Existing products are updated with _build_update_payload() instead, which
    sends only ERPNext-owned fields.
    - Template (has_variants): type_id configurable.
    - Variant (variant_of): type_id simple, with variant attributes in custom_attributes.
    Attribute set from Magento Settings → Item Group (on create only). Stock via inventory_sync.

    ERPNext is the sole source of truth for name/price: this payload always
    carries ERPNext's current item_name/price and is pushed on every sync, so
    Magento's copy is kept in lockstep with ERPNext rather than the reverse.
    Nothing in this app ever pulls name/price back from Magento into ERPNext —
    keep it that way; if Magento and ERPNext disagree on name/price, the next
    push overwrites Magento with ERPNext's value.
    """
    settings = frappe.get_single("Magento Settings")
    price = _get_item_price(doc.item_code, settings.price_list)
    description = doc.description or doc.item_name or ""
    attribute_set_id = _get_attribute_set_for_item_group(doc.item_group or "")

    status = 2 if doc.get("disabled") else (1 if doc.is_sales_item else 2)

    # Template (has_variants) → configurable; variant (variant_of) or standalone → simple
    is_template = bool(doc.get("has_variants"))
    type_id = "configurable" if is_template else "simple"

    custom_attributes = [
        {"attribute_code": "description", "value": description},
        {"attribute_code": "short_description", "value": description[:255]},
    ]

    # Variant: add configurable-option attributes so Magento can link this simple to the configurable
    if doc.get("variant_of"):
        for attr in _get_variant_attributes(doc.item_code):
            custom_attributes.append(attr)

    payload = {
        "sku": doc.item_code,
        "name": doc.item_name,
        "price": price,
        "status": status,
        "visibility": 4,
        "type_id": type_id,
        "attribute_set_id": attribute_set_id,
        "custom_attributes": custom_attributes,
        "extension_attributes": {
            "stock_item": {
                "manage_stock": True,
                "qty": 0,
                "is_in_stock": False,
            }
        },
    }

    if doc.get("weight_per_unit") and doc.weight_per_unit:
        payload["weight"] = float(doc.weight_per_unit)

    return payload


# Top-level fields ERPNext owns on an existing Magento product. Everything
# else (attribute set, visibility, descriptions, categories, images, stock,
# and any attributes filled in Magento) is set once on create and then left
# to Magento.
ERPNEXT_OWNED_UPDATE_FIELDS = ("sku", "name", "price", "status", "type_id", "weight")


def _build_update_payload(doc, create_payload=None):
    """
    Payload for updating a product that already exists in Magento: only the
    fields ERPNext owns (ERPNEXT_OWNED_UPDATE_FIELDS, plus variant option
    attributes so the configurable link keeps working).

    Magento's PUT /V1/products/{sku} loads the existing product and applies
    only the fields sent, so anything omitted keeps its current value. That
    is why this payload must NOT carry:
      - attribute_set_id: re-sending the Item Group mapping (or its default,
        4) moved products out of e.g. the "Books" set and dropped the
        attributes filled in there;
      - extension_attributes: stock_item {qty 0, out of stock} reset stock on
        every push (stock belongs to inventory_sync), and a partial
        extension_attributes can clear category links;
      - description/short_description/visibility: often edited in Magento;
      - an echo of every existing custom attribute: this PUT runs in the
        default store view, so echoing would pin every value as a store-view
        override that hides later "All Store Views" edits.
    """
    payload = create_payload or _build_product_payload(doc)
    update = {k: payload[k] for k in ERPNEXT_OWNED_UPDATE_FIELDS if k in payload}

    variant_attributes = _get_variant_attributes(doc.item_code) if doc.get("variant_of") else []
    if variant_attributes:
        update["custom_attributes"] = variant_attributes

    return update


# ---------------------------------------------------------------------------
# Doc event hook (real-time, called on every Item save)
# ---------------------------------------------------------------------------

def _safe_hook(label):
    """
    Decorator: never let a connector doc-event hook raise.
    A failure inside any of these hooks must not abort the user's save —
    we log the traceback and return cleanly. Magento sync is best-effort.
    """
    def _wrap(fn):
        def _inner(doc, method):
            try:
                return fn(doc, method)
            except Exception:
                try:
                    frappe.log_error(
                        frappe.get_traceback(),
                        f"Connector Hook Failed: {label}",
                    )
                except Exception:
                    # Logging itself must not propagate
                    pass
        _inner.__name__ = fn.__name__
        _inner.__doc__ = fn.__doc__
        return _inner
    return _wrap


@_safe_hook("Item.on_item_save")
def on_item_save(doc, method):
    """
    Hook: Item after_insert / on_update.
    - Disabled Item with an existing Magento map → enqueue removal of the
      Magento product + map (same as deleting the Item).
    - Deselected sync_to_magento → enqueue removal from Magento and map.
    - Enabled sync_to_magento + eligible (allowed group, and hand-picked when
      the group is "Selected Items Only") + not disabled → enqueue push.

    The actual Magento API calls run in a background worker (deduplicated
    by item_code) AFTER the current ERPNext transaction commits. This keeps
    the user's save fast and prevents Magento outages or slow responses
    from breaking the Item form.
    """
    if not _is_sync_enabled():
        return

    item_code = (doc.get("item_code") or doc.get("name") or "").strip()
    if not item_code:
        return

    if doc.get("disabled"):
        # Never push disabled Items. If already synced, remove from Magento.
        if _has_magento_map(item_code) or get_magento_product_id(item_code):
            _enqueue_product_sync(item_code, mode="disable")
        return

    if not doc.get("sync_to_magento"):
        if get_magento_product_id(item_code) or _has_magento_map(item_code):
            _enqueue_product_sync(item_code, mode="remove")
        return

    if not is_item_eligible_for_magento(doc.get("item_group"), item_code):
        # Group not in "Item Groups to Sync", or a "Selected Items Only" group
        # and this item was not picked. An existing Magento product is left
        # alone on purpose (it may have been curated in Magento).
        return

    _enqueue_product_sync(item_code, mode="push")


@_safe_hook("Item.on_item_trash")
def on_item_trash(doc, method):
    """
    Hook: Item on_trash.
    ERPNext is the source of truth for products — when an Item is deleted,
    queue the Magento removal (sent once the delete commits).
    """
    item_code = (doc.get("item_code") or doc.get("name") or "").strip()
    if not item_code:
        return

    # Snapshot the map before deleting it: the removal is sent after commit,
    # when neither the Item nor the map exists any more.
    map_row = frappe.db.get_value(
        "Magento Product Map",
        item_code,
        ["magento_product_id", "magento_sku"],
        as_dict=True,
    ) or {}
    has_map = bool(map_row)

    # Delete the connector's map rows now, in the same transaction, so Frappe's
    # link check (which runs after on_trash) does not block the Item delete
    # ("Item X is linked with Magento Product Map X"). If the delete fails for
    # another reason the transaction rolls back and the maps come back too.
    _delete_item_maps(item_code)

    if not _is_magento_enabled():
        return

    # Only attempt Magento removal when this item was intended for Magento sync
    # or had a map entry (pending maps often have magento_product_id=0).
    if not doc.get("sync_to_magento") and not has_map:
        return

    _enqueue_product_sync(
        item_code,
        mode="remove",
        details={
            "magento_product_id": map_row.get("magento_product_id") or doc.get("magento_product_id"),
            "magento_sku": map_row.get("magento_sku") or item_code,
        },
    )


def _delete_item_maps(item_code):
    """Remove every connector map row linked to an Item (no commit — caller's transaction)."""
    frappe.db.delete("Magento Product Map", {"item_code": item_code})
    frappe.db.delete("Remote Site Product Map", {"item_code": item_code})


@_safe_hook("Item Price.on_item_price_change")
def on_item_price_change(doc, method):
    """
    Hook: Item Price after_insert / on_update / on_trash.
    When the configured Magento selling price list changes, enqueue a push
    of that item to Magento.
    """
    if not _is_sync_enabled():
        return

    item_code = (doc.get("item_code") or "").strip()
    if not item_code:
        return

    configured_price_list = frappe.db.get_single_value("Magento Settings", "price_list")
    if not configured_price_list:
        return

    if doc.get("price_list") != configured_price_list:
        return

    if not doc.get("selling"):
        return

    item = frappe.db.get_value(
        "Item", item_code, ["disabled", "sync_to_magento", "item_group"], as_dict=True
    )
    if not item or item.get("disabled") or not item.get("sync_to_magento"):
        return
    if not is_item_eligible_for_magento(item.get("item_group"), item_code):
        return

    _enqueue_product_sync(item_code, mode="push")


# ---------------------------------------------------------------------------
# Disable / remove product from Magento
# ---------------------------------------------------------------------------

def disable_in_magento(item_code, strict=False):
    """
    Remove the Magento product for an ERPNext Item that has been disabled —
    same outcome as deleting the Item: the Magento product is deleted and the
    map row + Item Magento fields are cleared. Re-enabling the Item later
    simply re-creates the product on the next push.

    A failed delete keeps the map row; meanwhile the product is set to
    Disabled (best effort) so it cannot be sold. With strict=True (queue
    handler) the failure is raised so the queue retries it, and a row for an
    Item re-enabled since raises TaskNoLongerApplies.
    """
    if not _is_magento_enabled():
        return

    # Job may have been queued before the user re-enabled the Item.
    if frappe.db.exists("Item", item_code) and not frappe.db.get_value(
        "Item", item_code, "disabled"
    ):
        frappe.logger("connector").info(
            f"disable_in_magento: Item '{item_code}' is no longer disabled; skipping."
        )
        if strict:
            raise TaskNoLongerApplies("Item is no longer disabled")
        return

    map_row = frappe.db.get_value(
        "Magento Product Map",
        item_code,
        ["magento_product_id", "magento_sku"],
        as_dict=True,
    ) or {}
    magento_id = map_row.get("magento_product_id") or get_magento_product_id(item_code)
    sku = (map_row.get("magento_sku") or item_code or "").strip() or item_code

    if not magento_id and not map_row:
        return

    note = ""
    if magento_id:
        try:
            client = MagentoClient()
            try:
                client.delete_product(sku)
            except MagentoAPIError as e:
                if e.status_code != 404:
                    raise
                note = "Product already absent in Magento; map cleared."
        except Exception as exc:
            if not strict:
                frappe.log_error(frappe.get_traceback(), "Connector: Remove disabled Item from Magento")
            # Keep the product off the storefront until the retry succeeds.
            try:
                MagentoClient().update_product(sku, {"status": 2})
            except Exception:
                pass
            if strict:
                raise exc
            create_log(
                operation="Remove from Magento",
                status="Failed",
                doctype_name="Item",
                document_name=item_code,
                magento_id=magento_id,
                error_message="Failed to delete Magento product for disabled Item; will retry on cleanup.",
            )
            return

    delete_map(item_code)
    if frappe.db.exists("Item", item_code):
        frappe.db.set_value(
            "Item",
            item_code,
            {
                "magento_product_id": None,
                "magento_last_synced_on": None,
                "magento_sync_error": "",
            },
        )
    frappe.db.commit()
    create_log(
        operation="Remove from Magento",
        status="Success",
        doctype_name="Item",
        document_name=item_code,
        magento_id=magento_id,
        error_message=note,
    )
    frappe.logger("connector").info(
        f"disable_in_magento: Item '{item_code}' is disabled; Magento product removed."
    )


def cleanup_disabled_items_from_magento():
    """
    Safety net: queue removal of Magento products for ERPNext Items that are
    still disabled but still have a Magento Product Map row (the Item was
    disabled while sync was off, or an older removal never finished). A row
    that is already queued is left as it is.
    """
    if not _is_magento_enabled():
        return

    rows = frappe.db.sql(
        """
        SELECT m.item_code
        FROM `tabMagento Product Map` m
        INNER JOIN `tabItem` i ON i.name = m.item_code
        WHERE i.disabled = 1
        ORDER BY m.modified ASC
        LIMIT %(limit)s
        """,
        {"limit": BATCH_SIZE},
        as_dict=True,
    )
    if not rows:
        return

    entries = [(row["item_code"], product_key(row["item_code"]), False) for row in rows]
    added = enqueue_scheduled_bulk("Product Disable", "Item", entries)
    kick_worker()
    frappe.logger("connector").info(
        f"cleanup_disabled_items_from_magento: queued removal for {added} disabled item(s)."
    )


def remove_from_magento(item_code, magento_product_id=None, magento_sku=None, strict=False):
    """
    Delete (or disable) the Magento product for an ERPNext Item, then remove
    the map entry and clear Magento fields on the Item when it still exists.

    Used when Sync to Magento is unchecked or when the Item is deleted —
    ERPNext is the single source of truth for the catalog. On Item delete the
    map is already gone, so on_item_trash passes its id/sku in explicitly.

    With strict=True (queue handler) a Magento failure is raised before the
    map is touched, so the queue retries it. A delete Magento refuses that is
    followed by a successful disable still counts as done.
    """
    map_row = frappe.db.get_value(
        "Magento Product Map",
        item_code,
        ["magento_product_id", "magento_sku"],
        as_dict=True,
    ) or {}
    magento_id = (
        map_row.get("magento_product_id")
        or magento_product_id
        or get_magento_product_id(item_code)
    )
    sku = (map_row.get("magento_sku") or magento_sku or item_code or "").strip() or item_code

    if magento_id:
        try:
            client = MagentoClient()
            try:
                client.delete_product(sku)
            except MagentoAPIError as e:
                if e.status_code == 404:
                    pass  # already gone
                elif strict and e.is_unavailable:
                    # Keep the product off sale while the removal is retried.
                    try:
                        client.update_product(sku, {"status": 2})
                    except Exception:
                        pass
                    raise
                else:
                    # Fall back to disabling if Magento refuses hard delete.
                    try:
                        client.update_product(sku, {"status": 2})
                    except MagentoAPIError as disable_err:
                        if disable_err.status_code != 404:
                            raise
        except Exception:
            if strict:
                raise
            frappe.log_error(frappe.get_traceback(), "Connector: Remove from Magento")

    if map_row or frappe.db.exists("Magento Product Map", item_code):
        delete_map(item_code)

    if frappe.db.exists("Item", item_code):
        frappe.db.set_value(
            "Item",
            item_code,
            {
                "magento_product_id": None,
                "magento_last_synced_on": None,
                "magento_sync_error": "",
            },
        )
    frappe.db.commit()
    create_log(
        operation="Remove from Magento",
        status="Success",
        doctype_name="Item",
        document_name=item_code,
        magento_id=magento_id,
    )


# ---------------------------------------------------------------------------
# Single-item push (called directly or from a batch job)
# ---------------------------------------------------------------------------

@frappe.whitelist()
def push_item_to_magento(item_code):
    """
    Whitelisted "Push to Magento" button on the Item form. Requires write
    permission on the Item. Pushes now and returns the result; if Magento is
    unreachable the change is queued and sent once Magento is back.
    """
    require_item_write(item_code)
    if not _is_sync_enabled():
        return {
            "success": False,
            "queued": False,
            "error": "Magento sync is switched off in Magento Settings.",
        }
    try:
        result = push_item_strict(item_code)
        if (result or {}).get("success"):
            # Magento now has this item's current data; a waiting row would only repeat it.
            drop_tasks([product_key(item_code)])
        return result
    except TaskNoLongerApplies as exc:
        return {"success": False, "queued": False, "error": str(exc)}
    except TaskDeferred:
        return {
            "success": False,
            "queued": False,
            "error": f"Another push for '{item_code}' is still running. Try again in a minute.",
        }
    except MagentoAPIError as exc:
        if exc.is_unavailable:
            _enqueue_product_sync(item_code, mode="push")
            return {"success": False, "queued": True, "error": str(exc)}
        record_push_failure(item_code, exc)
        return {"success": False, "queued": False, "error": str(exc)}
    except Exception as exc:
        record_push_failure(item_code, exc)
        return {"success": False, "queued": False, "error": str(exc)}


# A push normally takes seconds; the lock expires on its own if a worker dies
# mid-push. A second caller waits up to PUSH_LOCK_WAIT_SECONDS for the first.
PUSH_LOCK_TTL_SECONDS = 300
PUSH_LOCK_WAIT_SECONDS = 60


def push_item_strict(item_code, client=None):
    """
    Push a single ERPNext Item to Magento (no permission check).

    Serialised per item: a queue send and the "Push to Magento" button can
    target the same item at once, and running them in parallel makes both
    create the product in Magento and race on the map row. Raises
    TaskDeferred when another push holds the lock.

    Raises on any Magento failure, TaskNoLongerApplies when the item should
    not be pushed any more. Returns a result dict on success.
    """
    lock = None
    try:
        cache = frappe.cache()
        lock = cache.lock(
            cache.make_key(f"connector:magento_push:{item_code}"),
            timeout=PUSH_LOCK_TTL_SECONDS,
            blocking_timeout=PUSH_LOCK_WAIT_SECONDS,
        )
        acquired = lock.acquire()
    except Exception as e:
        # Never let a Redis hiccup block syncing; fall back to an unlocked push.
        frappe.logger("connector").warning(
            f"push_item_strict: could not take push lock for '{item_code}': {e}"
        )
        lock = None
        acquired = True

    if not acquired:
        raise TaskDeferred(60)

    try:
        return _push_strict_unlocked(item_code, client)
    finally:
        if lock is not None:
            try:
                lock.release()
            except Exception:
                # Lock already expired (push outlived the TTL); nothing to free.
                pass


def _push_strict_unlocked(item_code, client=None):
    if not _is_sync_enabled():
        # Switched off mid-run: keep the row (nothing counted) for when it is back on.
        raise TaskDeferred(300)

    if not item_code or not frappe.db.exists("Item", item_code):
        raise TaskNoLongerApplies(f"Item '{item_code}' no longer exists")

    doc = frappe.get_doc("Item", item_code)

    if doc.get("disabled"):
        # Disabled Items are never synced. If Magento still has them, remove.
        if _has_magento_map(item_code) or get_magento_product_id(item_code):
            disable_in_magento(item_code, strict=True)
            return {"success": True, "disabled": True}
        raise TaskNoLongerApplies("Item is disabled")

    if not doc.get("sync_to_magento"):
        raise TaskNoLongerApplies("Sync to Magento is off for this Item")

    if not is_item_eligible_for_magento(doc.item_group, item_code):
        raise TaskNoLongerApplies("Item's group is not synced to Magento")

    payload = _build_product_payload(doc)
    client = client or MagentoClient()

    try:
        existing_product = client.get_product(item_code)
    except MagentoAPIError as e:
        if e.status_code != 404:
            raise
        existing_product = None

    if existing_product:
        # Only ERPNext-owned fields; Magento keeps everything else.
        payload = _build_update_payload(doc, payload)
        result = client.update_product(item_code, payload)
    else:
        result = client.create_product(payload)

    magento_product_id = result.get("id")

    # Magento's 'name' is store-view scoped, so a store-specific PUT only updates
    # that one store view. Push name + status to the 'all' scope so it is visible
    # across every store view (price is globally scoped and doesn't need this).
    client.update_product_global_scope(item_code, {
        "name": doc.item_name,
        "status": payload.get("status", 1),
    }, strict=True)

    # If this item is a variant, link it to the configurable product in Magento
    if doc.get("variant_of"):
        _link_variant_to_configurable(client, doc.variant_of, doc.item_code, strict=True)

    # Only now has the whole change reached Magento.
    upsert_map(item_code, magento_product_id, item_code, status="Synced")

    # Do not bump Item.modified — otherwise the item looks "edited since
    # last sync" and the next catch-up re-selects the same SKUs forever.
    frappe.db.set_value(
        "Item",
        item_code,
        {
            "magento_product_id": magento_product_id,
            "magento_last_synced_on": frappe.utils.now_datetime(),
            "magento_sync_error": "",
        },
        update_modified=False,
    )
    frappe.db.commit()

    create_log(
        operation="Product Push",
        status="Success",
        doctype_name="Item",
        document_name=item_code,
        magento_id=magento_product_id,
        request_payload=payload,
        response_payload=result,
    )

    # Pull image and other data back from Magento into ERPNext (best effort).
    image_result = _pull_magento_data_for_item(client, item_code)

    return {
        "success": True,
        "magento_product_id": magento_product_id,
        "image": image_result,
    }


def _pull_magento_data_for_item(client, item_code):
    """
    After a successful product push, pull image and other product data back
    from Magento into ERPNext. This runs inline (not enqueued) so the user
    sees the result immediately when clicking "Push to Magento".

    Returns a dict describing what was pulled.
    """
    from connector.sync.image_sync import _extract_base_image_url, _get_item_image_field

    result = {"image_updated": False, "image_url": None, "error": None}

    image_field = _get_item_image_field()
    if not image_field:
        result["error"] = "no_image_field_on_item"
        return result

    magento_url = frappe.db.get_single_value("Magento Settings", "magento_url")
    if not magento_url:
        result["error"] = "no_magento_url"
        return result
    magento_url = magento_url.rstrip("/")

    sku = item_code
    try:
        media_entries = client.get_product_media(sku)
    except Exception as e:
        result["error"] = f"media_fetch_failed: {e}"
        frappe.logger("connector").warning(
            f"_pull_magento_data_for_item: media fetch failed for {item_code}: {e}"
        )
        return result

    if not media_entries:
        result["error"] = "no_media_in_magento"
        return result

    # Real media base (CDN / cloud storage) from Magento; falls back to
    # {magento_url}/media/ inside the helper when None.
    base_image_url = _extract_base_image_url(
        media_entries, magento_url, client.get_media_base_url()
    )
    if not base_image_url:
        result["error"] = "no_base_image_type"
        return result

    result["image_url"] = base_image_url

    try:
        current_image = frappe.db.get_value("Item", item_code, image_field)
        if current_image != base_image_url:
            frappe.db.set_value(
                "Item", item_code, image_field, base_image_url,
                update_modified=False,
            )
            frappe.db.commit()
            result["image_updated"] = True
            frappe.logger("connector").info(
                f"_pull_magento_data_for_item: image updated for {item_code} → {base_image_url}"
            )
    except Exception as e:
        result["error"] = f"image_save_failed: {e}"
        frappe.logger("connector").warning(
            f"_pull_magento_data_for_item: image save failed for {item_code}: {e}"
        )

    return result


def _link_variant_to_configurable(client, parent_item_code, variant_sku, strict=False):
    """
    Link a simple product (variant) to its configurable parent in Magento.
    parent_item_code = ERPNext template Item code (= Magento configurable SKU).
    Skips if already linked. With strict=True any failure is raised so the
    queue retries the variant (templates are sent first); otherwise it is
    logged and the push carries on.
    """
    try:
        children = client.get_configurable_children(parent_item_code)
        existing_skus = set()
        for c in children or []:
            if isinstance(c, dict) and c.get("sku"):
                existing_skus.add(c["sku"])
            elif isinstance(c, str):
                existing_skus.add(c)
        if variant_sku in existing_skus:
            return
        client.add_child_to_configurable(parent_item_code, variant_sku)
        frappe.logger("connector").info(
            f"Linked variant {variant_sku} to configurable {parent_item_code} in Magento."
        )
    except MagentoAPIError as e:
        if strict:
            raise
        # Parent may not exist yet, or already linked; don't fail the variant push
        frappe.logger("connector").warning(
            f"Could not link variant {variant_sku} to configurable {parent_item_code}: {e}"
        )
    except Exception as e:
        if strict:
            raise
        frappe.log_error(
            f"Link variant to configurable: {e}\n{frappe.get_traceback()}",
            "Connector: Link Variant to Configurable",
        )


def record_push_failure(item_code, exc, payload=None):
    """
    Record a refused push: map status Failed, the error on the Item, and a
    Failed sync log. Retry timing lives on the queue row, not here.
    """
    error_msg = str(exc)
    if not isinstance(exc, MagentoAPIError):
        frappe.log_error(frappe.get_traceback(), "Magento Product Sync Error")

    current_id = frappe.db.get_value("Magento Product Map", item_code, "magento_product_id") or 0
    upsert_map(item_code, current_id, item_code, status="Failed")

    if frappe.db.exists("Item", item_code):
        frappe.db.set_value(
            "Item", item_code, "magento_sync_error", error_msg[:500], update_modified=False
        )
    frappe.db.commit()

    create_log(
        operation="Product Push",
        status="Failed",
        doctype_name="Item",
        document_name=item_code,
        error_message=error_msg,
        request_payload=payload,
    )


# ---------------------------------------------------------------------------
# Scheduled: hourly catch-up (adds queue rows; the worker does the batching)
# ---------------------------------------------------------------------------

def _as_datetime(value):
    """Normalize DB/datetime values for reliable modified-vs-synced comparisons."""
    if not value:
        return None
    if hasattr(value, "year"):
        return value
    try:
        return frappe.utils.get_datetime(value)
    except Exception:
        return value


def _get_items_needing_full_sync():
    """
    Return sorted list of item codes that still need a push, restricted to
    the Item Groups configured in "Item Groups to Sync" (Magento Settings)
    and, for "Selected Items Only" groups, to the hand-picked items.

    An item needs syncing if:
      - it has no Magento Product Map row yet (never synced), or
      - its map status is "Pending" (checked — not found in Magento), or
      - its map status is "Failed", or
      - its map status is "Synced" but the item was edited in ERPNext since
        the last successful sync (keeps ERPNext as the source of truth).

    Items already "Synced" with no changes since — whether that map entry
    came from a real push or from "Rebuild Product Maps" — are skipped, so
    this complements the rebuild tool instead of re-pushing everything it
    just restored. Templates sort before variants.
    """
    items = get_eligible_item_rows(
        {"sync_to_magento": 1, "disabled": 0},
        ["item_code", "modified", "magento_last_synced_on", "has_variants", "variant_of"],
    )
    if not items:
        return []

    item_codes = [item["item_code"] for item in items]
    map_rows = {
        row["item_code"]: row
        for row in frappe.get_all(
            "Magento Product Map",
            filters={"item_code": ["in", item_codes]},
            fields=["item_code", "sync_status", "last_synced_on"],
        )
    }

    to_sync = []
    for item in items:
        item_code = item["item_code"]
        map_row = map_rows.get(item_code)
        status = (map_row or {}).get("sync_status")

        if status != "Synced":
            # No map row yet, "Pending" or "Failed".
            to_sync.append(item_code)
            continue

        # Already Synced — only re-push if ERPNext data changed since then.
        # Prefer map.last_synced_on (set by upsert_map) over the Item field so
        # connector metadata writes cannot keep an item permanently "stale".
        last_sync = _as_datetime(
            (map_row or {}).get("last_synced_on") or item.get("magento_last_synced_on")
        )
        modified = _as_datetime(item.get("modified"))
        if not last_sync or (modified and modified > last_sync):
            to_sync.append(item_code)

    by_code = {item["item_code"]: item for item in items}
    to_sync.sort(key=lambda c: (0 if (by_code.get(c) or {}).get("has_variants") else 1, c))
    return to_sync


def full_product_sync():
    """
    Hourly catch-up (and "Sync All Products Now"): add a queue row for every
    item that needs a push and has no row yet. Rows already waiting — even On
    Hold or Needs Attention — are left alone; a real edit to the Item resets
    its row through the save hook. Returns the number of rows added.
    """
    if not _is_sync_enabled():
        return 0

    to_sync = _get_items_needing_full_sync()
    if not to_sync:
        frappe.logger("connector").info("full_product_sync: nothing needs syncing.")
        return 0

    templates = set(
        frappe.get_all(
            "Item",
            filters={"name": ["in", to_sync], "has_variants": 1},
            pluck="name",
        ) or []
    )
    entries = [(code, product_key(code), code in templates) for code in to_sync]
    added = enqueue_scheduled_bulk("Product Push", "Item", entries)
    kick_worker()
    frappe.logger("connector").info(
        f"full_product_sync: {len(to_sync)} item(s) need syncing; {added} new queue row(s)."
    )
    return added


# ---------------------------------------------------------------------------
# Queue handlers
# ---------------------------------------------------------------------------

def _send_product_push(row, client):
    push_item_strict(row["reference_name"], client)


def _on_product_push_rejected(row, exc):
    record_push_failure(row["reference_name"], exc)


def _send_product_disable(row, client):
    disable_in_magento(row["reference_name"], strict=True)


def _send_product_remove(row, client):
    item_code = row["reference_name"]
    item = frappe.db.get_value(
        "Item", item_code, ["disabled", "sync_to_magento", "item_group"], as_dict=True
    )
    if (
        item
        and not item.get("disabled")
        and item.get("sync_to_magento")
        and is_item_eligible_for_magento(item.get("item_group"), item_code)
    ):
        raise TaskNoLongerApplies("Sync to Magento was switched back on for this Item")
    details = row.get("details") or {}
    remove_from_magento(
        item_code,
        details.get("magento_product_id"),
        details.get("magento_sku"),
        strict=True,
    )


# ---------------------------------------------------------------------------
# Legacy job targets (remove one release after the sync-queue deploy)
# ---------------------------------------------------------------------------
# RQ jobs queued before the deploy still name these functions. They now only
# hand the work to the sync queue, so nothing queued at deploy time is lost.

def _push_item_to_magento(item_code):
    _enqueue_product_sync(item_code, mode="push")


def _run_batch_product_sync(item_codes, time_budget_seconds=None):
    for item_code in item_codes or []:
        _enqueue_product_sync(item_code, mode="push")


def _run_batch_disabled_cleanup(item_codes):
    for item_code in item_codes or []:
        _enqueue_product_sync(item_code, mode="disable")


def run_full_product_sync_chunk(chunk_no=0):
    full_product_sync()


register_handler("Product Push", _send_product_push, _on_product_push_rejected)
register_handler("Product Disable", _send_product_disable)
register_handler("Product Remove", _send_product_remove)
