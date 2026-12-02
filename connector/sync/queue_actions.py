"""
Desk actions for the Magento Sync Queue: Sync now, Retry, Discard, and the
summary shown on Magento Settings. System Manager only.

Sync now checks Magento first. If Magento still does not answer, nothing is
changed and the reason is returned for the screen. Otherwise every row that
is Retrying, On Hold or Needs Attention goes back to Queued and the worker
starts.
"""

import json

import frappe

from connector.api.magento_client import MagentoAPIError, MagentoClient
from connector.connector.doctype.magento_sync_log.magento_sync_log import create_log
from connector.security.permissions import require_admin
from connector.sync import sync_queue as sq
from connector.sync.sync_queue import (
    LOG_OPERATION,
    ORDER_TASKS,
    QUEUE,
    WORKER_JOB_ID,
    WORKER_METHOD,
    WORKER_TIMEOUT,
    is_claim_fresh,
)

RESETTABLE_STATES = ["Retrying", "On Hold", "Needs Attention"]

UNAVAILABLE_MESSAGES = {
    "not_configured": "Magento connection is not configured.",
    "credentials": "Magento refused the connector's credentials.",
    "unreachable": "Magento is still unreachable.",
}


def _names(names):
    if isinstance(names, str):
        try:
            names = json.loads(names or "[]")
        except ValueError:
            names = [names]
    return [n for n in (names or []) if n]


def _start_worker():
    frappe.enqueue(
        WORKER_METHOD,
        queue="long",
        timeout=WORKER_TIMEOUT,
        job_id=WORKER_JOB_ID,
        deduplicate=True,
    )


def _reset(rows, now):
    """Put rows back to Queued (fresh start); rows being sent right now are skipped."""
    count = 0
    for row in rows:
        if is_claim_fresh(row.get("claimed_at"), now):
            continue
        frappe.db.set_value(QUEUE, row["name"], {
            "status": "Queued",
            "attempts": 0,
            "next_try_at": None,
            "queued_at": now,
        }, update_modified=False)
        count += 1
    return count


@frappe.whitelist()
def sync_now():
    """Check Magento; if it answers, send everything that is waiting."""
    require_admin()
    try:
        MagentoClient().ping()
    except MagentoAPIError as exc:
        reason = exc.unavailable_reason or "unreachable"
        return {"ok": False, "message": UNAVAILABLE_MESSAGES[reason], "reason": reason}
    except Exception:
        return {"ok": False, "message": UNAVAILABLE_MESSAGES["unreachable"], "reason": "unreachable"}

    sq.clear_down()
    now = frappe.utils.now_datetime()
    rows = frappe.get_all(
        QUEUE,
        filters={"status": ["in", RESETTABLE_STATES]},
        fields=["name", "claimed_at"],
    ) or []
    reset = _reset(rows, now)
    frappe.db.commit()
    _start_worker()
    return {"ok": True, "reset": reset}


@frappe.whitelist()
def retry_rows(names):
    """Send the selected rows again (fresh start)."""
    require_admin()
    names = _names(names)
    if not names:
        return {"reset": 0}
    rows = frappe.get_all(QUEUE, filters={"name": ["in", names]}, fields=["name", "claimed_at"]) or []
    reset = _reset(rows, frappe.utils.now_datetime())
    frappe.db.commit()
    if reset:
        _start_worker()
    return {"reset": reset}


@frappe.whitelist()
def discard_rows(names):
    """
    Delete the selected rows. Order updates are gone for good; product, stock
    and attribute changes come back at the next catch-up if the item still
    differs from Magento.
    """
    require_admin()
    names = _names(names)
    if not names:
        return {"discarded": 0, "permanent": 0}
    now = frappe.utils.now_datetime()
    rows = frappe.get_all(
        QUEUE,
        filters={"name": ["in", names]},
        fields=["name", "claimed_at", "task_type", "reference_doctype", "reference_name"],
    ) or []
    rows = [r for r in rows if not is_claim_fresh(r.get("claimed_at"), now)]
    if not rows:
        return {"discarded": 0, "permanent": 0}

    frappe.db.delete(QUEUE, {"name": ["in", [r["name"] for r in rows]]})
    frappe.db.commit()
    user = frappe.session.user
    for row in rows:
        create_log(
            operation=LOG_OPERATION.get(row.get("task_type"), row.get("task_type")),
            status="Skipped",
            doctype_name=row.get("reference_doctype"),
            document_name=row.get("reference_name"),
            error_message=f"Discarded by {user}",
        )
    permanent = sum(1 for r in rows if r.get("task_type") in ORDER_TASKS)
    return {"discarded": len(rows), "permanent": permanent}


@frappe.whitelist()
def get_queue_summary():
    """Counts and outage state for the Magento Settings notice."""
    require_admin()

    def count(status):
        return frappe.db.count(QUEUE, {"status": status})

    outage = sq.get_outage()
    return {
        "waiting": count("Queued") + count("Retrying"),
        "on_hold": count("On Hold"),
        "needs_attention": count("Needs Attention"),
        "down_since": str(outage["since"]) if outage else None,
        "down_reason": (outage or {}).get("reason") or "",
        "retry_hours": sq.retry_window_hours(),
    }


# ---------------------------------------------------------------------------
# Resync from the Magento Sync Log (list → select failed logs → Actions → Resync)
# ---------------------------------------------------------------------------

def _resync_log(log, seen_orders):
    """Queue the change behind one failed log. Returns (rows_queued, skip_reason)."""
    from connector.sync import attribute_sync, product_sync, status_sync

    operation = log.get("operation") or ""
    doctype = log.get("doctype_name") or ""
    document = (log.get("document_name") or "").strip()

    if log.get("status") != "Failed":
        return 0, "Only failed logs can be resynced."

    item_operations = ("Product Push", "Disable in Magento", "Remove from Magento", "Inventory Push")
    if operation in item_operations and (doctype != "Item" or not document):
        return 0, "The log does not name one document to resync."

    if operation in ("Product Push", "Disable in Magento", "Inventory Push"):
        if not frappe.db.exists("Item", document):
            return 0, f"Item {document} no longer exists."
        if operation == "Product Push":
            product_sync._enqueue_product_sync(document, mode="push")
        elif operation == "Disable in Magento":
            product_sync._enqueue_product_sync(document, mode="disable")
        else:
            sq.enqueue_task("Stock Push", "Item", document, replace_key=product_sync.stock_key(document))
        return 1, None

    if operation == "Remove from Magento":
        magento_id = str(log.get("magento_id") or "").strip()
        if not magento_id.isdigit():
            return 0, "No Magento product id in the log, so the product cannot be found again."
        product_sync._enqueue_product_sync(
            document,
            mode="remove",
            details={"magento_product_id": int(magento_id), "magento_sku": document},
        )
        return 1, None

    if operation == "Attribute Map":
        if doctype != "Item Attribute" or not document:
            return 0, "The log does not name one document to resync."
        sq.enqueue_task(
            "Attribute Values", "Item Attribute", document,
            replace_key=attribute_sync.attribute_key(document),
        )
        return 1, None

    if operation == "Status Sync":
        if doctype != "Sales Order" or not document:
            return 0, "The log does not name one document to resync."
        if document in seen_orders:
            return 0, None
        seen_orders.add(document)
        queued = status_sync.queue_order_updates_for_sales_order(document)
        if not queued:
            return 0, f"Every update for {document} has already reached Magento or is already waiting."
        return queued, None

    return 0, f"{operation or 'This'} changes are not sent to Magento through the sync queue."


@frappe.whitelist()
def resync_from_logs(names):
    """
    Put the changes behind the selected failed Magento Sync Logs back into
    the sync queue. Returns {"queued": rows, "skipped": [{log, document, reason}]}.
    """
    require_admin()
    names = _names(names)
    if not names:
        return {"queued": 0, "skipped": []}

    logs = frappe.get_all(
        "Magento Sync Log",
        filters={"name": ["in", names]},
        fields=["name", "operation", "status", "doctype_name", "document_name", "magento_id"],
    ) or []

    queued = 0
    skipped = []
    seen_orders = set()
    for log in logs:
        count, reason = _resync_log(log, seen_orders)
        queued += count
        if reason:
            skipped.append({"log": log["name"], "document": log.get("document_name") or "", "reason": reason})

    frappe.db.commit()
    if queued:
        sq.kick_worker()
    return {"queued": queued, "skipped": skipped}

