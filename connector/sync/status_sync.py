"""
Status Sync: ERPNext document events → Magento order status comments

Simple, one-way rule: the Magento order stays at "processing" for the entire
ERPNext fulfilment workflow.  Each step adds an informational comment to the
Magento order history so the Magento admin can see what is happening.

  Sales Order.on_submit    → Magento "processing" + comment
  Sales Order.on_cancel    → Magento order cancelled

  Delivery Note.on_submit  → Magento "processing" comment (goods dispatched)
  Sales Invoice.on_submit  → Magento "processing" comment (invoice raised)
  Delivery Note / Sales Invoice on_cancel → informational comment only

Every update goes through the Magento Sync Queue (connector/sync/sync_queue.py)
as its own row; rows for one Magento order are sent in the order they were
made. The handlers below:
  - drop a row whose ERPNext document has since been cancelled (or the reverse);
  - never post the same comment twice (a resend reads the order history first);
  - never move an order Magento already completed, closed or cancelled back to
    "processing" — such an order only gets the comment.

The Magento admin marks the order "complete" manually once physical delivery
is confirmed.  The ERPNext connector never auto-completes.
"""

import datetime
import json

import frappe
from connector.api.magento_client import MagentoAPIError
from connector.connector.doctype.magento_sync_log.magento_sync_log import create_log
from connector.sync.queue_worker import TaskNoLongerApplies, register_handler
from connector.sync.sync_queue import ORDER_TASKS, QUEUE, enqueue_task, is_claim_fresh
from connector.utils import is_magento_enabled, is_magento_sync_enabled


# ── Guards ─────────────────────────────────────────────────────────────────


# Kept as module-level names: tests patch them.
_is_magento_enabled = is_magento_enabled
_is_sync_enabled = is_magento_sync_enabled

# Magento order states/statuses that must never be moved back to processing.
CLOSED_STATES = ("complete", "closed", "canceled")

# The status is only moved to "processing" from these; any other state
# (on hold, pending payment, payment review, custom states) gets the comment only.
OPEN_STATES = ("new", "processing")
OPEN_STATUSES = ("pending", "processing")


def _queue_order_task(task_type, so_name, magento_order_id, comment, source_doctype,
                      source_name, expect_docstatus):
    """One queue row per order update; rows for the same Magento order go out in order."""
    magento_order_id = int(magento_order_id)
    enqueue_task(
        task_type,
        "Sales Order",
        so_name,
        group_key=str(magento_order_id),
        details={
            "magento_order_id": magento_order_id,
            "comment": comment,
            "source_doctype": source_doctype,
            "source_name": source_name,
            "expect_docstatus": expect_docstatus,
        },
    )


# ── Sales Order hooks ──────────────────────────────────────────────────────


def on_sales_order_submit(doc, method):
    """
    Hook: Sales Order.on_submit
    Confirms the order in ERPNext and queues Magento status → processing.
    """
    logger = frappe.logger("connector")
    if not _is_sync_enabled():
        logger.info(f"on_sales_order_submit: sync disabled — skipping {doc.name}")
        return

    magento_order_id = doc.get("magento_order_id")
    if not magento_order_id:
        return

    logger.info(f"on_sales_order_submit: queuing status push for {doc.name} (Magento #{magento_order_id})")
    _queue_order_task(
        "Order Status", doc.name, magento_order_id,
        f"Order confirmed in ERPNext (Sales Order {doc.name}). Now being processed.",
        "Sales Order", doc.name, 1,
    )


def on_sales_order_cancel(doc, method):
    """
    Hook: Sales Order.on_cancel → cancel the Magento order.

    A "processing" update for this Sales Order that is still waiting is
    dropped first: sending it would create a Magento invoice right before the
    cancel.
    """
    logger = frappe.logger("connector")
    if not _is_sync_enabled():
        logger.info(f"on_sales_order_cancel: sync disabled — skipping {doc.name}")
        return

    magento_order_id = doc.get("magento_order_id")
    if not magento_order_id:
        return

    _drop_waiting_submit_rows(doc.name)
    logger.info(f"on_sales_order_cancel: queuing cancel for {doc.name} (Magento #{magento_order_id})")
    _queue_order_task(
        "Order Cancel", doc.name, magento_order_id, "", "Sales Order", doc.name, 2,
    )


def _drop_waiting_submit_rows(so_name):
    """Delete waiting Order Status rows created by this Sales Order's submit."""
    rows = frappe.get_all(
        QUEUE,
        filters={"task_type": "Order Status", "reference_doctype": "Sales Order", "reference_name": so_name},
        fields=["name", "details", "claimed_at"],
    ) or []
    now = frappe.utils.now_datetime()
    names = []
    for row in rows:
        try:
            details = json.loads(row.get("details") or "{}")
        except (TypeError, ValueError):
            continue
        if details.get("source_doctype") != "Sales Order" or details.get("source_name") != so_name:
            continue
        if is_claim_fresh(row.get("claimed_at"), now):
            continue
        names.append(row["name"])
    if names:
        frappe.db.delete(QUEUE, {"name": ["in", names]})


# ── Delivery Note hooks ────────────────────────────────────────────────────


def on_delivery_note_submit(doc, method):
    """
    Hook: Delivery Note.on_submit
    Queues a "goods dispatched" comment for each linked Magento order.
    """
    if not _is_sync_enabled():
        return

    for so_name, magento_order_id in _magento_orders_for_dn(doc):
        items_summary = ", ".join(
            f"{i.item_code} × {i.qty}"
            for i in (doc.get("items") or [])
            if i.get("against_sales_order") == so_name
        ) or "—"

        tracking = doc.get("lr_no") or ""
        comment = (
            f"Delivery Note {doc.name} submitted in ERPNext — goods dispatched. "
            f"Items: {items_summary}."
        )
        if tracking:
            comment += f" Tracking: {tracking}."

        _queue_order_task(
            "Order Status", so_name, magento_order_id, comment, "Delivery Note", doc.name, 1,
        )


def on_delivery_note_cancel(doc, method):
    """Hook: Delivery Note.on_cancel — queues an informational comment."""
    if not _is_sync_enabled():
        return

    for so_name, magento_order_id in _magento_orders_for_dn(doc):
        _queue_order_task(
            "Order Comment", so_name, magento_order_id,
            f"Delivery Note {doc.name} was cancelled in ERPNext.",
            "Delivery Note", doc.name, 2,
        )


# ── Sales Invoice hooks ────────────────────────────────────────────────────


def on_sales_invoice_submit(doc, method):
    """Hook: Sales Invoice.on_submit — queues an "invoice raised" comment."""
    if not _is_sync_enabled():
        return

    for so_name, magento_order_id in _magento_orders_for_si(doc):
        comment = (
            f"Sales Invoice {doc.name} raised in ERPNext. "
            f"Amount: {doc.currency} {doc.grand_total}."
        )
        _queue_order_task(
            "Order Status", so_name, magento_order_id, comment, "Sales Invoice", doc.name, 1,
        )


def on_sales_invoice_cancel(doc, method):
    """Hook: Sales Invoice.on_cancel — queues an informational comment."""
    if not _is_sync_enabled():
        return

    for so_name, magento_order_id in _magento_orders_for_si(doc):
        _queue_order_task(
            "Order Comment", so_name, magento_order_id,
            f"Sales Invoice {doc.name} was cancelled in ERPNext.",
            "Sales Invoice", doc.name, 2,
        )


# ── Queue handlers ─────────────────────────────────────────────────────────


def _check_source(row):
    """Drop the row when the ERPNext document that caused it changed state since."""
    details = row.get("details") or {}
    expect = details.get("expect_docstatus")
    if expect is None:
        return
    doctype = details.get("source_doctype")
    name = details.get("source_name")
    docstatus = frappe.db.get_value(doctype, name, "docstatus") if doctype and name else None
    if docstatus is None:
        raise TaskNoLongerApplies(f"{doctype} {name} no longer exists")
    if int(docstatus) != int(expect):
        raise TaskNoLongerApplies(
            f"{doctype} {name} was {'cancelled' if int(docstatus) == 2 else 'changed'} since"
        )


def _order_closed(order):
    state = (order.get("state") or "").strip().lower()
    status = (order.get("status") or "").strip().lower()
    return state in CLOSED_STATES or status in CLOSED_STATES


def _may_set_processing(order):
    state = (order.get("state") or "").strip().lower()
    status = (order.get("status") or "").strip().lower()
    if state and state not in OPEN_STATES:
        return False
    return status in OPEN_STATUSES


def _log_success(row, payload):
    create_log(
        operation="Status Sync",
        status="Success",
        doctype_name="Sales Order",
        document_name=row.get("reference_name"),
        magento_id=str((row.get("details") or {}).get("magento_order_id") or ""),
        response_payload=payload,
    )


def _log_status_failure(row, exc):
    details = row.get("details") or {}
    if isinstance(exc, MagentoAPIError) and exc.status_code:
        message = f"[HTTP {exc.status_code}] {exc}"
    else:
        message = str(exc)
    create_log(
        operation="Status Sync",
        status="Failed",
        doctype_name="Sales Order",
        document_name=row.get("reference_name"),
        magento_id=str(details.get("magento_order_id") or ""),
        error_message=message,
    )


def _mirror_status(sales_order, magento_order_id, status):
    frappe.db.set_value(
        "Sales Order", sales_order, "magento_order_status", status,
        update_modified=False,
    )
    _update_order_map_status(magento_order_id, status)
    frappe.db.commit()


def send_order_status(row, client):
    """
    Order Status row: set the Magento order to "processing" with a comment.
    Reads the order first: an already-posted comment is not posted again, and
    only an order Magento still shows as new/pending (or processing) has its
    status changed — every other order (complete, closed, cancelled, on hold,
    pending payment, ...) only gets the comment.
    """
    _check_source(row)
    details = row["details"]
    order_id = int(details["magento_order_id"])
    comment = details.get("comment") or ""

    order = client.get_order(order_id) or {}
    if client.order_has_comment(order, comment):
        # An earlier send got through (its result was never recorded).
        if not _order_closed(order) and (order.get("status") or "").strip().lower() == "processing":
            _mirror_status(row["reference_name"], order_id, "processing")
        _log_success(row, {"already_sent": True, "comment": comment[:200]})
        return

    if not _may_set_processing(order):
        client.add_order_comment(order_id, comment)
        _log_success(row, {
            "comment_only": True,
            "magento_status": order.get("status") or order.get("state"),
            "comment": comment[:200],
        })
        return

    client.update_order_status(
        order_id=order_id,
        status="processing",
        comment=comment,
        notify_customer=False,
    )
    _mirror_status(row["reference_name"], order_id, "processing")
    _log_success(row, {"status": "processing", "comment": comment[:200]})


def send_order_comment(row, client):
    """
    Order Comment row: informational comment only. Never requests
    "processing", which would also try to create a Magento invoice. The
    history is always read first, so a resend — including one after a worker
    died between the POST and recording it — never posts the comment twice.
    """
    _check_source(row)
    details = row["details"]
    order_id = int(details["magento_order_id"])
    comment = details.get("comment") or ""

    order = client.get_order(order_id) or {}
    if client.order_has_comment(order, comment):
        return

    client.add_order_comment(order_id, comment)
    _log_success(row, {"comment": comment[:200]})


def send_order_cancel(row, client):
    """Order Cancel row: POST /V1/orders/{id}/cancel. Magento answering false is a refusal."""
    _check_source(row)
    order_id = int(row["details"]["magento_order_id"])

    # An earlier attempt may have gone through before it timed out or the
    # worker died, so look before cancelling (Magento answers false twice).
    order = client.get_order(order_id) or {}
    state = (order.get("state") or order.get("status") or "").strip().lower()
    already_cancelled = state == "canceled"

    if not already_cancelled:
        result = client.cancel_order(order_id)
        if result is False:
            raise MagentoAPIError(f"Magento refused to cancel order {order_id}.", status_code=409)

    _mirror_status(row["reference_name"], order_id, "canceled")
    _log_success(row, {"action": "order_cancelled"})


register_handler("Order Status", send_order_status, _log_status_failure)
register_handler("Order Comment", send_order_comment, _log_status_failure)
register_handler("Order Cancel", send_order_cancel, _log_status_failure)


# ── Resync failed order updates ────────────────────────────────────────────
#
# Order updates that failed before the sync queue existed cannot be replayed
# from the Sync Log (it never stored the comment). Instead, every Magento-linked
# Sales Order, Delivery Note and Sales Invoice submitted or cancelled in the
# window queues the update its hook would have queued. The handlers make this
# safe to repeat: they read Magento's history (no duplicate comments), drop
# updates whose document changed since, and never reopen a closed order.

RESYNC_MAX_DAYS = 365

# Sales Order statuses that prove the submit / cancel already reached Magento.
_SUBMIT_DONE = ("processing", "complete", "closed", "canceled")


def _resync_since(days):
    try:
        days = int(days)
    except (TypeError, ValueError):
        frappe.throw("Days must be a whole number between 1 and 365.")
    if days < 1 or days > RESYNC_MAX_DAYS:
        frappe.throw("Days must be a whole number between 1 and 365.")
    return days, frappe.utils.now_datetime() - datetime.timedelta(days=days)


def _waiting_order_sources():
    """(source_doctype, source_name, expect_docstatus) of order rows already in the queue."""
    waiting = set()
    for row in frappe.get_all(QUEUE, filters={"task_type": ["in", list(ORDER_TASKS)]}, fields=["details"]) or []:
        try:
            details = json.loads(row.get("details") or "{}")
        except (TypeError, ValueError):
            continue
        waiting.add((details.get("source_doctype"), details.get("source_name"), details.get("expect_docstatus")))
    return waiting


def _linked_documents(doctype, child, link_field, since):
    return frappe.db.sql(
        f"""
        SELECT DISTINCT d.name, d.docstatus, d.modified
        FROM `tab{doctype}` d
        INNER JOIN `tab{child}` i ON i.parent = d.name
        INNER JOIN `tabSales Order` so ON so.name = i.{link_field}
        WHERE d.docstatus IN (1, 2)
          AND d.modified >= %(since)s
          AND COALESCE(so.magento_order_id, '') != ''
        """,
        {"since": since},
        as_dict=True,
    ) or []


def _resync_candidates(since):
    """[(modified, doctype, name, docstatus)] oldest first, minus updates already done or waiting."""
    found = []
    for so in frappe.get_all(
        "Sales Order",
        filters={"magento_order_id": ["is", "set"], "docstatus": ["in", [1, 2]], "modified": [">=", since]},
        fields=["name", "docstatus", "modified", "magento_order_status"],
    ) or []:
        mirrored = (so.get("magento_order_status") or "").strip().lower()
        if so["docstatus"] == 1 and mirrored in _SUBMIT_DONE:
            continue
        if so["docstatus"] == 2 and mirrored == "canceled":
            continue
        found.append((so["modified"], "Sales Order", so["name"], so["docstatus"]))

    for doctype, child, link_field in (
        ("Delivery Note", "Delivery Note Item", "against_sales_order"),
        ("Sales Invoice", "Sales Invoice Item", "sales_order"),
    ):
        for doc in _linked_documents(doctype, child, link_field, since):
            found.append((doc["modified"], doctype, doc["name"], doc["docstatus"]))

    waiting = _waiting_order_sources()
    found = [f for f in found if (f[1], f[2], f[3]) not in waiting]
    found.sort(key=lambda f: f[0])
    return found


def resync_order_updates(days=14, dry_run=False):
    """
    Queue the order updates for Magento-linked documents submitted or cancelled
    in the last `days` days. With dry_run, only count them.
    """
    days, since = _resync_since(days)
    if not _is_sync_enabled():
        frappe.throw("Magento sync is switched off in Magento Settings.")

    candidates = _resync_candidates(since)
    counts = {"Sales Order": 0, "Delivery Note": 0, "Sales Invoice": 0}
    for _modified, doctype, _name, _docstatus in candidates:
        counts[doctype] += 1
    result = {
        "days": days,
        "sales_orders": counts["Sales Order"],
        "delivery_notes": counts["Delivery Note"],
        "sales_invoices": counts["Sales Invoice"],
        "total": len(candidates),
        "queued": False,
    }
    if dry_run:
        return result

    hooks = {
        ("Sales Order", 1): on_sales_order_submit,
        ("Sales Order", 2): on_sales_order_cancel,
        ("Delivery Note", 1): on_delivery_note_submit,
        ("Delivery Note", 2): on_delivery_note_cancel,
        ("Sales Invoice", 1): on_sales_invoice_submit,
        ("Sales Invoice", 2): on_sales_invoice_cancel,
    }
    for _modified, doctype, name, docstatus in candidates:
        hooks[(doctype, int(docstatus))](frappe.get_doc(doctype, name), "resync")
    frappe.db.commit()
    result["queued"] = True
    return result


# ── Legacy job targets (remove one release after the sync-queue deploy) ──
# RQ jobs queued before the deploy still name these functions. They now only
# add a queue row, so an order update queued at deploy time is not lost. The
# source document is unknown here, so the row skips the docstatus check.


def _queue_legacy(task_type, sales_order, magento_order_id, comment):
    magento_order_id = int(magento_order_id)
    enqueue_task(
        task_type,
        "Sales Order",
        sales_order,
        group_key=str(magento_order_id),
        details={
            "magento_order_id": magento_order_id,
            "comment": comment,
            "source_doctype": "Sales Order",
            "source_name": sales_order,
            "expect_docstatus": None,
        },
    )


def _push_processing_comment(sales_order, magento_order_id, comment):
    _queue_legacy("Order Status", sales_order, magento_order_id, comment)


def _push_order_comment(sales_order, magento_order_id, comment):
    _queue_legacy("Order Comment", sales_order, magento_order_id, comment)


def cancel_magento_order(sales_order, magento_order_id):
    _queue_legacy("Order Cancel", sales_order, magento_order_id, "")


# Kept for backwards compatibility
push_order_status_to_magento = _push_processing_comment


# ── Private helpers ────────────────────────────────────────────────────────


def _update_order_map_status(magento_order_id, new_status):
    from connector.connector.doctype.magento_order_map.magento_order_map import update_status
    update_status(magento_order_id, new_status)


def _magento_orders_for_dn(dn):
    """Yield (so_name, magento_order_id) for every Magento-linked SO in this DN."""
    seen = set()
    for item in (dn.get("items") or []):
        so_name = item.get("against_sales_order") or ""
        if not so_name or so_name in seen:
            continue
        seen.add(so_name)
        magento_order_id = frappe.db.get_value("Sales Order", so_name, "magento_order_id")
        if magento_order_id:
            yield so_name, int(magento_order_id)


def _magento_orders_for_si(si):
    """Yield (so_name, magento_order_id) for every Magento-linked SO in this SI."""
    seen = set()
    for item in (si.get("items") or []):
        so_name = item.get("sales_order") or ""
        if not so_name or so_name in seen:
            continue
        seen.add(so_name)
        magento_order_id = frappe.db.get_value("Sales Order", so_name, "magento_order_id")
        if magento_order_id:
            yield so_name, int(magento_order_id)
