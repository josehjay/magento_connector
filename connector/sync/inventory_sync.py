"""
Inventory Sync: ERPNext Bin (chosen warehouses) → Magento Stock

Scheduled every 15 minutes via tasks.py.

Pushes AVAILABLE stock — SUM(actual_qty - reserved_qty) over the warehouses
listed in Magento Settings → Stock Warehouses (all non-group warehouses when
none are chosen), floored at 0. Subtracting reserved_qty stops Magento from
selling units already promised to open Sales Orders.

Only changes are pushed: an item is queued when its qty differs from the
Magento Product Map's last_pushed_qty, when it was never pushed, or when the
last push is older than FULL_RESYNC_HOURS (safety net for edits made directly
in Magento or lost requests).

The scheduled job only decides WHICH items need a push and adds Stock Push
rows to the Magento Sync Queue; the queue worker sends them through
send_stock(), which reads the quantity at send time so a row that waited
through an outage always sends the current figure. One PUT per item is kept
on purpose: Magento's async bulk APIs need message-queue consumers we cannot
verify are running.
"""

from datetime import timedelta

import frappe
from connector.api.magento_client import MagentoClient  # noqa: F401 (tests assert it is never built)
from connector.connector.doctype.magento_sync_log.magento_sync_log import (
    create_log,
)
from connector.sync.queue_worker import TaskNoLongerApplies, register_handler
from connector.sync.product_sync import stock_key
from connector.sync.sync_queue import enqueue_scheduled_bulk, kick_worker
from connector.utils import is_magento_enabled

# Kept as a module-level name: tests patch it.
_is_magento_enabled = is_magento_enabled

FULL_RESYNC_HOURS = 24
QTY_EPSILON = 1e-6



def _resolve_send_stock(per_item, send_stock_global):
    """
    True if stock should be sent to Magento for this item.
    Per-item magento_send_stock overrides: Yes = send, No = don't send, blank = use global.
    """
    if per_item == "No":
        return False
    if per_item == "Yes":
        return True
    return bool(send_stock_global)


def _should_send_stock_for_item(item_code, send_stock_global):
    """Single-item variant (kept for callers/tests); sync_inventory batches this lookup."""
    try:
        per_item = frappe.db.get_value("Item", item_code, "magento_send_stock")
    except Exception:
        return bool(send_stock_global)
    return _resolve_send_stock(per_item, send_stock_global)


def _get_stock_warehouses():
    """Warehouses chosen in Magento Settings → Stock Warehouses (empty = all)."""
    try:
        return [
            w for w in frappe.get_all(
                "Magento Stock Warehouse",
                filters={"parent": "Magento Settings", "parenttype": "Magento Settings"},
                pluck="warehouse",
            ) if w
        ]
    except Exception:
        # Child doctype not migrated yet → behave as "all warehouses".
        return []


def _get_enabled_items_send_flags(item_codes):
    """
    {item_code: magento_send_stock} for enabled Items, in one query
    (replaces the per-item get_value N+1). Falls back to blank flags when the
    custom field does not exist.
    """
    try:
        rows = frappe.get_all(
            "Item",
            filters={"name": ["in", item_codes], "disabled": 0},
            fields=["name", "magento_send_stock"],
        )
        return {r["name"]: r.get("magento_send_stock") for r in rows}
    except Exception:
        names = frappe.get_all(
            "Item",
            filters={"name": ["in", item_codes], "disabled": 0},
            pluck="name",
        )
        return {n: None for n in names}


def _get_available_qty(item_codes, warehouses):
    """
    {item_code: available qty} in one aggregate query.
    Available = SUM(actual_qty - reserved_qty), floored at 0.
    """
    if warehouses:
        warehouse_clause = "AND b.warehouse IN %(warehouses)s"
    else:
        warehouse_clause = "AND w.is_group = 0"
    rows = frappe.db.sql(
        f"""
        SELECT b.item_code,
               SUM(IFNULL(b.actual_qty, 0) - IFNULL(b.reserved_qty, 0)) AS available_qty
        FROM `tabBin` b
        INNER JOIN `tabWarehouse` w ON w.name = b.warehouse
        WHERE b.item_code IN %(item_codes)s
          {warehouse_clause}
        GROUP BY b.item_code
        """,
        {"item_codes": item_codes, "warehouses": warehouses or [""]},
        as_dict=True,
    )
    return {row["item_code"]: max(0.0, float(row["available_qty"] or 0)) for row in rows}


def _needs_push(qty, last_pushed_qty, last_stock_push_on, resync_before):
    if not last_stock_push_on or last_pushed_qty is None:
        return True
    if abs(float(qty) - float(last_pushed_qty)) > QTY_EPSILON:
        return True
    return frappe.utils.get_datetime(last_stock_push_on) < resync_before


def sync_inventory():
    """
    Main entry point called by the scheduler (enqueued by tasks.sync_inventory).
    Only items with a Synced Magento Product Map row, enabled in ERPNext and
    allowed by Send Stock (global + per-Item override) are considered; of
    those, the changed / stale ones get a Stock Push row in the sync queue.
    """
    if not _is_magento_enabled():
        return

    sync_enabled = frappe.db.get_single_value("Magento Settings", "sync_enabled")
    if not sync_enabled:
        return

    send_stock_global = _send_stock_global()

    mapped_items = frappe.get_all(
        "Magento Product Map",
        filters={"sync_status": "Synced"},
        fields=["name", "item_code", "magento_sku", "last_pushed_qty", "last_stock_push_on"],
    )
    if not mapped_items:
        return

    mapped = {row["item_code"]: row for row in mapped_items}

    # Never push stock for disabled ERPNext Items; honour Send Stock flags.
    send_flags = _get_enabled_items_send_flags(list(mapped))
    item_codes = [
        code for code in mapped
        if code in send_flags and _resolve_send_stock(send_flags[code], send_stock_global)
    ]
    if not item_codes:
        return

    warehouses = _get_stock_warehouses()
    qty_map = _get_available_qty(item_codes, warehouses)

    now = frappe.utils.now_datetime()
    resync_before = now - timedelta(hours=FULL_RESYNC_HOURS)
    to_push = []
    for code in item_codes:
        qty = qty_map.get(code, 0.0)
        row = mapped[code]
        if _needs_push(qty, row.get("last_pushed_qty"), row.get("last_stock_push_on"), resync_before):
            to_push.append(code)

    unchanged = len(item_codes) - len(to_push)
    if not to_push:
        frappe.logger("connector").info(
            f"sync_inventory: nothing to push ({unchanged} items unchanged)."
        )
        return

    added = enqueue_scheduled_bulk(
        "Stock Push", "Item", [(code, stock_key(code), False) for code in to_push]
    )
    kick_worker()
    frappe.logger("connector").info(
        f"sync_inventory: {len(to_push)} item(s) need a stock push ({added} new queue row(s)), "
        f"{unchanged} unchanged (warehouses: {', '.join(warehouses) if warehouses else 'all'})."
    )


def _send_stock_global():
    value = frappe.db.get_single_value("Magento Settings", "send_stock_to_magento")
    return True if value is None else value


# ---------------------------------------------------------------------------
# Queue handler
# ---------------------------------------------------------------------------

def send_stock(row, client):
    """Stock Push row: send the item's CURRENT available quantity to Magento."""
    item_code = row["reference_name"]
    map_row = frappe.db.get_value(
        "Magento Product Map", item_code, ["name", "magento_sku", "sync_status"], as_dict=True
    )
    if not map_row or map_row.get("sync_status") != "Synced":
        raise TaskNoLongerApplies("Item is not synced to Magento")

    item = frappe.db.get_value("Item", item_code, ["disabled", "magento_send_stock"], as_dict=True)
    if not item or item.get("disabled"):
        raise TaskNoLongerApplies("Item is disabled or gone")
    if not _resolve_send_stock(item.get("magento_send_stock"), _send_stock_global()):
        raise TaskNoLongerApplies("Send Stock is off for this Item")

    qty = _get_available_qty([item_code], _get_stock_warehouses()).get(item_code, 0.0)
    sku = map_row.get("magento_sku") or item_code
    client.update_stock(sku, qty)
    frappe.db.set_value(
        "Magento Product Map",
        map_row.get("name") or item_code,
        {"last_pushed_qty": qty, "last_stock_push_on": frappe.utils.now_datetime()},
        update_modified=False,
    )


def _log_stock_failure(row, exc):
    create_log(
        operation="Inventory Push",
        status="Failed",
        doctype_name="Item",
        document_name=row.get("reference_name"),
        error_message=str(exc),
    )


register_handler("Stock Push", send_stock, _log_stock_failure)
