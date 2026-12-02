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


@frappe.whitelist()
def resync_order_updates(days=14, dry_run=1):
    """
    Resync failed order updates from the last `days` days. Defaults to a
    preview (counts only); pass dry_run=0 to queue them.
    """
    require_admin()
    from connector.sync import status_sync

    preview = str(dry_run).strip().lower() not in ("0", "false", "no", "")
    return status_sync.resync_order_updates(days, dry_run=preview)
