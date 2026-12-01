"""
Magento Sync Queue worker.

Takes due rows from the Magento Sync Queue, calls the handler registered for
each row's task type, and decides what a failure means:

  outage    — Magento is not answering properly (no response, 5xx, 429,
              refused credentials, not configured). Confirmed with one cheap
              check request before it is believed. The run stops, every
              waiting row shows Retrying, and no row is charged an attempt.
  rejection — Magento answered and refused this change, or the handler hit
              an unexpected error. The row is retried after 5, then 20
              minutes; the third rejection marks it Needs Attention.

While Magento is down, each run sends only the check request, on the
5/10/20/40/60-minute schedule, and moves rows past the retry window On Hold.

Handlers raise; they never swallow Magento errors. A handler signals
"this change no longer applies" with TaskNoLongerApplies and "try again in a
moment" (item lock busy) with TaskDeferred.

Design: docs/superpowers/specs/2026-12-01-magento-sync-queue-design.md
"""

import datetime
import json
import time

import frappe

from connector.api.magento_client import MagentoAPIError, MagentoClient
from connector.connector.doctype.magento_sync_log.magento_sync_log import create_log
from connector.sync import sync_queue as sq
from connector.sync.sync_queue import (
    CLAIM_STALE_SECONDS,
    LOG_OPERATION,
    QUEUE,
    as_datetime,
    is_claim_fresh,
)
from connector.utils import is_magento_sync_enabled

# Kept as a module-level name: tests patch it.
_is_sync_enabled = is_magento_sync_enabled


class TaskNoLongerApplies(Exception):
    """The change is moot (item deleted, order cancelled, ...): drop the row."""


class TaskDeferred(Exception):
    """Try again shortly without counting an attempt (e.g. the item lock is busy)."""

    def __init__(self, seconds=60):
        super().__init__(f"Deferred for {seconds}s")
        self.seconds = seconds


REJECTION_BACKOFF_MIN = (5, 20)
MAX_REJECTIONS = 3
BATCH_SIZE = 50
TIME_BUDGET_SECONDS = 1500  # job timeout is 1800
MAX_ERROR_CHARS = 2000

_ROW_FIELDS = [
    "name", "task_type", "reference_doctype", "reference_name", "details",
    "attempts", "group_key", "priority", "queued_at", "creation", "claimed_at",
    "next_try_at", "last_tried_at", "first_failed_at", "status", "changed_while_sending",
    "replace_key",
]

HANDLERS = {}


class Handler:
    __slots__ = ("send", "on_rejected")

    def __init__(self, send, on_rejected=None):
        self.send = send
        self.on_rejected = on_rejected


def register_handler(task_type, send, on_rejected=None):
    """send(row: dict, client) -> None; on_rejected(row: dict, exc) -> None."""
    HANDLERS[task_type] = Handler(send, on_rejected)


def load_handlers():
    """Import every module that registers a handler (they register at import)."""
    import connector.sync.attribute_sync  # noqa: F401
    import connector.sync.inventory_sync  # noqa: F401
    import connector.sync.product_sync  # noqa: F401
    import connector.sync.status_sync  # noqa: F401


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

def process_queue(time_budget_seconds=TIME_BUDGET_SECONDS):
    result = {"sent": 0, "dropped": 0, "rejected": 0, "outage": False}
    if not _is_sync_enabled():
        return result

    load_handlers()
    now = _now()

    client = None
    outage = sq.get_outage()
    if outage:
        sq.apply_hold(outage, now)
        if not frappe.db.exists(QUEUE, {"status": ["in", ["Queued", "Retrying"]]}):
            return result
        if not sq.check_due(outage, now):
            return result
        try:
            client = MagentoClient()
            client.ping()
        except MagentoAPIError as exc:
            if exc.is_unavailable:
                sq.mark_down(exc.unavailable_reason, now)
                sq.record_failed_check(now)
                result["outage"] = True
                return result
            # Magento answered (just not with a 2xx): it is reachable again.
            client = None
        except Exception:
            sq.record_failed_check(now)
            result["outage"] = True
            return result
        sq.clear_down()

    deadline = time.monotonic() + time_budget_seconds
    seen = set()
    stock_sent = 0

    while True:
        page = _fetch_page(seen)
        if not page:
            break
        stop = False
        for row in page:
            seen.add(row["name"])
            if not _is_due(row, now):
                continue
            if time.monotonic() > deadline:
                stop = True
                break
            # Sync may be switched off while a long run is under way: stop
            # at once and leave every remaining row exactly as it is.
            if not _is_sync_enabled():
                stop = True
                break
            if _waits_behind_earlier(row):
                continue
            if _superseded(row):
                continue

            if client is None:
                client = _build_client(result, now)
                if client is None:
                    return _finish(result, stock_sent)

            outcome, task_type = _process_row(row["name"], client, result)
            if outcome == "outage":
                stop = True
                break
            if outcome == "sent" and task_type == "Stock Push":
                stock_sent += 1
        if stop:
            break

    return _finish(result, stock_sent)


def _finish(result, stock_sent):
    if stock_sent:
        create_log(
            operation="Inventory Push",
            status="Success",
            doctype_name="Bin",
            document_name="Bulk Sync",
            response_payload={"updated": stock_sent},
        )
    return result


def _now():
    return frappe.utils.now_datetime()


def _fetch_page(seen):
    filters = {"status": ["in", ["Queued", "Retrying"]]}
    if seen:
        filters["name"] = ["not in", list(seen)]
    return frappe.get_all(
        QUEUE,
        filters=filters,
        fields=_ROW_FIELDS,
        order_by="priority asc, queued_at asc, creation asc",
        limit_page_length=BATCH_SIZE,
    ) or []


def _is_due(row, now):
    next_try = as_datetime(row.get("next_try_at"))
    if next_try and next_try > now:
        return False
    return not is_claim_fresh(row.get("claimed_at"), now)


def _waits_behind_earlier(row):
    """Order updates go out in the order they happened: an older row for the same order blocks this one."""
    group = row.get("group_key")
    if not group:
        return False
    return bool(frappe.db.exists(QUEUE, {
        "group_key": group,
        "creation": ["<", row.get("creation")],
        "name": ["!=", row["name"]],
    }))


def _superseded(row):
    """
    Two hooks racing can insert two rows for one item. Only the newest is
    sent: an older duplicate is deleted without a send (handlers read live
    ERPNext data, so the newest row carries everything that matters).
    """
    key = row.get("replace_key")
    if not key:
        return False
    newer = frappe.db.exists(QUEUE, {
        "replace_key": key,
        "creation": [">", row.get("creation")],
        "name": ["!=", row["name"]],
    })
    if not newer:
        return False
    frappe.db.delete(QUEUE, {"name": row["name"]})
    frappe.db.commit()
    return True


def _build_client(result, now):
    try:
        return MagentoClient()
    except MagentoAPIError as exc:
        # Without a client no row can be sent: treat it like an outage.
        sq.mark_down(exc.unavailable_reason or "credentials", now)
    except Exception:
        frappe.log_error(frappe.get_traceback(), "Connector Sync Queue: Magento client failed")
        sq.mark_down("not_configured", now)
    _mark_waiting_retrying()
    result["outage"] = True
    return None


def _parse_details(raw):
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _claim(name, now):
    """
    Take the row for this run. The claim is a conditional UPDATE, so two
    workers can never both own a row, and the row is read back afterwards so
    the handler sends the row as it is NOW (a hook or a person may have
    changed or discarded it since the page was fetched). Returns the fresh
    row, or None when it is no longer ours to send.
    """
    frappe.db.sql(
        """
        UPDATE `tabMagento Sync Queue`
        SET claimed_at = %(now)s
        WHERE name = %(name)s
          AND status IN ('Queued', 'Retrying')
          AND (claimed_at IS NULL OR claimed_at < %(stale)s)
        """,
        {"now": now, "name": name, "stale": now - datetime.timedelta(seconds=CLAIM_STALE_SECONDS)},
    )
    frappe.db.commit()
    row = frappe.db.get_value(QUEUE, name, _ROW_FIELDS, as_dict=True)
    if not row or as_datetime(row.get("claimed_at")) != now:
        return None
    return dict(row)


def _release_changed(name):
    """A newer change arrived while this row was being sent: keep it for the next send."""
    frappe.db.set_value(QUEUE, name, {
        "changed_while_sending": 0,
        "claimed_at": None,
    }, update_modified=False)
    frappe.db.commit()


def _delete_unless_changed(name):
    """
    Delete the row unless a newer change was written into it while sending.
    The condition is part of the DELETE, so a hook committing at the same
    moment is never lost. Returns True when the row was deleted.
    """
    frappe.db.delete(QUEUE, {"name": name, "changed_while_sending": 0})
    frappe.db.commit()
    if frappe.db.exists(QUEUE, name):
        _release_changed(name)
        return False
    return True


def _update_unless_changed(name, values):
    """Write the outcome of a failed send, unless a newer change replaced the row meanwhile."""
    frappe.db.set_value(QUEUE, {"name": name, "changed_while_sending": 0}, values, update_modified=False)
    frappe.db.commit()
    if frappe.db.get_value(QUEUE, name, "changed_while_sending"):
        _release_changed(name)
        return False
    return True


def _process_row(name, client, result):
    """Claim, send and settle one row. Returns (outcome, task_type)."""
    now = _now()
    row = _claim(name, now)
    if row is None:
        return "skipped", None
    row["details"] = _parse_details(row.get("details"))
    task_type = row["task_type"]

    handler = HANDLERS.get(task_type)
    try:
        if handler is None:
            raise RuntimeError(f"No handler for task type {task_type}")
        handler.send(row, client)
    except TaskNoLongerApplies as exc:
        _rollback()
        if _delete_unless_changed(name):
            create_log(
                operation=LOG_OPERATION.get(task_type, task_type),
                status="Skipped",
                doctype_name=row.get("reference_doctype"),
                document_name=row.get("reference_name"),
                error_message=f"Dropped from the sync queue: {exc or 'no longer applies'}",
            )
            result["dropped"] += 1
        return "dropped", task_type
    except TaskDeferred as exc:
        _rollback()
        _update_unless_changed(name, {
            "next_try_at": now + datetime.timedelta(seconds=exc.seconds),
            "claimed_at": None,
        })
        return "deferred", task_type
    except Exception as exc:
        _rollback()
        if isinstance(exc, MagentoAPIError) and exc.is_unavailable and confirm_outage(exc):
            _update_unless_changed(name, {
                "status": "Retrying",
                "claimed_at": None,
                "last_tried_at": now,
                "last_error": _error_text(exc),
            })
            _mark_waiting_retrying()
            result["outage"] = True
            return "outage", task_type
        if _reject(row, exc, now, handler):
            result["rejected"] += 1
        return "rejected", task_type

    _delete_unless_changed(name)
    result["sent"] += 1
    return "sent", task_type


def confirm_outage(exc):
    """True when Magento really is unavailable (marked down); False when it answers."""
    reason = exc.unavailable_reason or "unreachable"
    if reason == "not_configured":
        sq.mark_down(reason, _now())
        return True
    try:
        MagentoClient().ping()
    except Exception:
        sq.mark_down(reason, _now())
        return True
    return False


def _mark_waiting_retrying():
    frappe.db.set_value(QUEUE, {"status": "Queued"}, "status", "Retrying", update_modified=False)
    frappe.db.commit()


def _reject(row, exc, now, handler):
    """Count a refusal against the row. Returns False when a newer change replaced it meanwhile."""
    attempts = int(row.get("attempts") or 0) + 1
    values = {
        "attempts": attempts,
        "last_tried_at": now,
        "last_error": _error_text(exc),
        "claimed_at": None,
    }
    if not row.get("first_failed_at"):
        values["first_failed_at"] = now
    if attempts >= MAX_REJECTIONS:
        values["status"] = "Needs Attention"
        values["next_try_at"] = None
    else:
        values["status"] = "Queued"
        values["next_try_at"] = now + datetime.timedelta(minutes=REJECTION_BACKOFF_MIN[attempts - 1])
    if not _update_unless_changed(row["name"], values):
        # The refusal was for an older version; the newer change gets a fresh start.
        return False

    if handler is not None and handler.on_rejected is not None:
        try:
            handler.on_rejected(row, exc)
        except Exception:
            try:
                frappe.log_error(frappe.get_traceback(), "Connector Sync Queue: rejection callback failed")
            except Exception:
                pass
    return True


def _error_text(exc):
    if isinstance(exc, MagentoAPIError) and exc.status_code:
        text = f"[HTTP {exc.status_code}] {exc}"
    else:
        text = str(exc) or exc.__class__.__name__
    if len(text) > MAX_ERROR_CHARS:
        text = text[: MAX_ERROR_CHARS - 20] + "\n…[truncated]"
    return text


def _rollback():
    try:
        frappe.db.rollback()
    except Exception:
        pass
