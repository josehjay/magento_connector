"""
Magento Sync Queue: every change the connector sends to Magento waits here
as one row until Magento accepts it.

This module owns the rows and the outage state:
  - enqueue_task / enqueue_scheduled_bulk / drop_tasks  — add, replace, drop rows
  - get_outage / mark_down / record_failed_check / clear_down / check_due
  - apply_hold  — rows past the retry window go On Hold and wait for Sync now
  - kick_worker — start connector.sync.queue_worker.process_queue

Hooks call enqueue_task inside the user's transaction, so a rolled-back save
leaves no row. The worker (queue_worker.py) does all Magento calls.

Design: docs/superpowers/specs/2026-12-01-magento-sync-queue-design.md
"""

import datetime
import hashlib
import json

import frappe
from frappe.utils.background_jobs import is_job_enqueued


QUEUE = "Magento Sync Queue"
SETTINGS = "Magento Settings"

ORDER_TASKS = ("Order Status", "Order Comment", "Order Cancel")

# Lower is sent first: order updates, then changes people just made, then
# rows the scheduled catch-up jobs found. Product templates go before their
# variants (+0 template, +1 everything else).
PRIORITY_ORDER = 10
PRIORITY_EVENT = 20
PRIORITY_SCHEDULED = 30

WORKER_JOB_ID = "connector_sync_queue_worker"
WORKER_METHOD = "connector.sync.queue_worker.process_queue"
WORKER_TIMEOUT = 1800

# A claim older than this belongs to a worker that died mid-send.
CLAIM_STALE_SECONDS = 900

DEFAULT_RETRY_HOURS = 24

# Minutes between Magento checks while it is down: 5, 10, 20, 40, then hourly.
CHECK_INTERVALS_MIN = (5, 10, 20, 40, 60)

BULK_LOOKUP_CHUNK = 500

# replace_key is a Data(140) column; longer keys keep a readable prefix plus a hash.
MAX_KEY_LENGTH = 140

# Magento Sync Log "operation" is a fixed Select; each task type logs under
# the operation the connector already used for that kind of change.
LOG_OPERATION = {
    "Product Push": "Product Push",
    "Product Disable": "Disable in Magento",
    "Product Remove": "Remove from Magento",
    "Stock Push": "Inventory Push",
    "Attribute Values": "Attribute Map",
    "Order Status": "Status Sync",
    "Order Comment": "Status Sync",
    "Order Cancel": "Status Sync",
}

_OUTAGE_FIELDS = (
    "magento_down_since",
    "magento_down_reason",
    "magento_last_check_at",
    "magento_check_count",
    "queue_hold_notified",
)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _now():
    return frappe.utils.now_datetime()


def as_datetime(value):
    """Parse a DB datetime value without depending on frappe (tests mock it)."""
    if not value:
        return None
    if isinstance(value, datetime.datetime):
        return value
    if isinstance(value, datetime.date):
        return datetime.datetime.combine(value, datetime.time())
    try:
        return datetime.datetime.fromisoformat(str(value).strip())
    except ValueError:
        return None


def is_claim_fresh(claimed_at, now=None):
    """True while a worker is (probably) still sending this row."""
    claimed = as_datetime(claimed_at)
    if not claimed:
        return False
    return ((now or _now()) - claimed).total_seconds() < CLAIM_STALE_SECONDS


def queue_key(key):
    """A replace key that fits the column; long keys stay distinct via a SHA-1 suffix."""
    if not key:
        return None
    key = str(key)
    if len(key) <= MAX_KEY_LENGTH:
        return key
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()
    return f"{key[:MAX_KEY_LENGTH - len(digest) - 1]}#{digest}"


def _initial_status():
    """Rows added while Magento is known to be down start as Retrying."""
    return "Retrying" if get_outage() else "Queued"


def _priority(task_type, scheduled, is_template):
    if task_type in ORDER_TASKS:
        return PRIORITY_ORDER
    base = PRIORITY_SCHEDULED if scheduled else PRIORITY_EVENT
    if task_type == "Product Push" and is_template:
        return base
    return base + 1


def _int(value, default=0):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------------------
# Adding, replacing and dropping rows
# ---------------------------------------------------------------------------

def enqueue_task(
    task_type,
    reference_doctype,
    reference_name,
    *,
    replace_key=None,
    group_key=None,
    details=None,
    scheduled=False,
    is_template=False,
    kick=True,
):
    """
    Add a change to the queue. Returns the row name, or None when a
    scheduled job found a change that is already queued.

    With a replace_key, a newer change replaces the waiting row for the same
    key (one row per item, not one per save). A scheduled job re-detecting
    the same difference never resets a row, so rows can still reach On Hold.
    Order tasks carry no replace_key: every update is kept, in order.

    Does not commit: the row belongs to the caller's transaction.
    """
    now = _now()
    payload = json.dumps(details or {}, default=str)
    priority = _priority(task_type, scheduled, is_template)
    replace_key = queue_key(replace_key)
    status = _initial_status()

    if replace_key:
        existing = frappe.db.get_value(
            QUEUE, {"replace_key": replace_key}, ["name", "claimed_at"], as_dict=True
        )
        if existing:
            if scheduled:
                return None
            values = {
                "task_type": task_type,
                "reference_doctype": reference_doctype,
                "reference_name": reference_name,
                "details": payload,
                "priority": priority,
                "status": status,
                "attempts": 0,
                "next_try_at": None,
                "first_failed_at": None,
                "last_error": "",
                "queued_at": now,
            }
            if is_claim_fresh(existing.get("claimed_at"), now):
                # The worker is sending the old version right now; make it
                # keep the row so this newer change is sent afterwards.
                values["changed_while_sending"] = 1
            frappe.db.set_value(QUEUE, existing["name"], values, update_modified=False)
            if kick:
                kick_worker()
            return existing["name"]

    name = _insert_row(
        task_type, reference_doctype, reference_name,
        replace_key=replace_key, group_key=group_key,
        details=payload, priority=priority, now=now, status=status,
    )
    if kick:
        kick_worker()
    return name


def _insert_row(task_type, reference_doctype, reference_name, *, replace_key, group_key,
                details, priority, now, status="Queued"):
    doc = frappe.new_doc(QUEUE)
    doc.task_type = task_type
    doc.reference_doctype = reference_doctype or ""
    doc.reference_name = str(reference_name or "")
    doc.replace_key = replace_key or ""
    doc.group_key = str(group_key) if group_key not in (None, "") else ""
    doc.details = details
    doc.priority = priority
    doc.status = status
    doc.attempts = 0
    doc.queued_at = now
    doc.insert(ignore_permissions=True)
    return doc.name


def enqueue_scheduled_bulk(task_type, reference_doctype, entries):
    """
    Add rows found by a scheduled catch-up job. `entries` is a list of
    (reference_name, replace_key, is_template). Keys that already have a row,
    in any state, are left alone. Returns the number of rows added.
    """
    entries = [(e[0], queue_key(e[1]), e[2]) for e in (entries or []) if e and e[1]]
    if not entries:
        return 0

    keys = [e[1] for e in entries]
    existing = set()
    for start in range(0, len(keys), BULK_LOOKUP_CHUNK):
        chunk = keys[start:start + BULK_LOOKUP_CHUNK]
        existing.update(
            frappe.get_all(QUEUE, filters={"replace_key": ["in", chunk]}, pluck="replace_key") or []
        )

    now = _now()
    status = _initial_status()
    added = 0
    seen = set()
    for reference_name, replace_key, is_template in entries:
        if replace_key in existing or replace_key in seen:
            continue
        seen.add(replace_key)
        _insert_row(
            task_type, reference_doctype, reference_name,
            replace_key=replace_key, group_key=None, details="{}",
            priority=_priority(task_type, True, is_template), now=now, status=status,
        )
        added += 1
    if added:
        frappe.db.commit()
    return added


def drop_tasks(replace_keys):
    """Delete waiting rows with these keys. Rows being sent are left alone."""
    keys = [queue_key(k) for k in (replace_keys or []) if k]
    if not keys:
        return 0
    now = _now()
    rows = frappe.get_all(
        QUEUE, filters={"replace_key": ["in", keys]}, fields=["name", "claimed_at"]
    ) or []
    names = [r["name"] for r in rows if not is_claim_fresh(r.get("claimed_at"), now)]
    if names:
        frappe.db.delete(QUEUE, {"name": ["in", names]})
    return len(names)


# ---------------------------------------------------------------------------
# Worker start
# ---------------------------------------------------------------------------

def kick_worker():
    """Start the worker after the current transaction commits (not while Magento is down)."""
    if get_outage() or is_worker_running():
        return
    try:
        frappe.enqueue(
            WORKER_METHOD,
            queue="long",
            timeout=WORKER_TIMEOUT,
            job_id=WORKER_JOB_ID,
            deduplicate=True,
            enqueue_after_commit=True,
        )
    except Exception:
        # The 5-minute schedule picks the row up anyway.
        frappe.logger("connector").warning("sync_queue: could not start the queue worker now.")


def is_worker_running():
    try:
        return bool(is_job_enqueued(WORKER_JOB_ID))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Outage state (Magento Settings hidden fields — survives a cache flush)
# ---------------------------------------------------------------------------

def retry_window_hours():
    hours = _int(frappe.db.get_single_value(SETTINGS, "queue_retry_hours"), 0)
    return hours if hours >= 1 else DEFAULT_RETRY_HOURS


def _single_datetime(field):
    """
    A Datetime field of Magento Settings, or None when empty. Frappe casts an
    empty Datetime on a Single to datetime(1, 1, 1), which must not read as
    "Magento has been down since year 1".
    """
    value = as_datetime(frappe.db.get_single_value(SETTINGS, field))
    if not value or value.year < 1900:
        return None
    return value


def get_outage():
    since = _single_datetime("magento_down_since")
    if not since:
        return None
    return {
        "since": since,
        "reason": frappe.db.get_single_value(SETTINGS, "magento_down_reason") or "unreachable",
        "last_check_at": _single_datetime("magento_last_check_at"),
        "check_count": _int(frappe.db.get_single_value(SETTINGS, "magento_check_count")),
    }


def _set(field, value):
    # update_modified=False: these writes must not make an open Magento
    # Settings form fail with "Document has been modified" on save.
    frappe.db.set_single_value(SETTINGS, field, value, update_modified=False)


def mark_down(reason, now=None):
    """Record that Magento is down. The start time of an ongoing outage is kept."""
    reason = reason or "unreachable"
    outage = get_outage()
    if outage:
        if outage.get("reason") != reason:
            _set("magento_down_reason", reason)
    else:
        _set("magento_down_since", now or _now())
        _set("magento_down_reason", reason)
        _set("magento_last_check_at", None)
        _set("magento_check_count", 0)
        _set("queue_hold_notified", 0)
    frappe.db.commit()


def record_failed_check(now=None):
    count = _int(frappe.db.get_single_value(SETTINGS, "magento_check_count"))
    _set("magento_last_check_at", now or _now())
    _set("magento_check_count", count + 1)
    frappe.db.commit()


def clear_down():
    for field in _OUTAGE_FIELDS:
        _set(field, 0 if field in ("magento_check_count", "queue_hold_notified") else None)
    frappe.db.commit()


def check_due(outage, now):
    """Is it time for the next Magento check? 5, 10, 20, 40, then every 60 minutes."""
    count = max(0, _int(outage.get("check_count")))
    interval = CHECK_INTERVALS_MIN[min(count, len(CHECK_INTERVALS_MIN) - 1)]
    base = outage.get("last_check_at") or outage.get("since")
    if not base:
        return True
    return now >= base + datetime.timedelta(minutes=interval)


# ---------------------------------------------------------------------------
# Hold rule
# ---------------------------------------------------------------------------

def apply_hold(outage, now):
    """
    Rows waiting longer than the retry window go On Hold. The window runs
    from the start of the outage or from the row's creation, whichever is
    later. Returns the number of rows moved.
    """
    hours = retry_window_hours()
    cutoff = now - datetime.timedelta(hours=hours)
    since = outage.get("since")
    if since and since >= cutoff:
        return 0

    rows = frappe.get_all(
        QUEUE,
        filters={"status": ["in", ["Queued", "Retrying"]]},
        fields=["name", "queued_at"],
    ) or []
    moved = 0
    for row in rows:
        queued = as_datetime(row.get("queued_at")) or since
        start = max(since, queued) if since and queued else (since or queued)
        if start and start < cutoff:
            frappe.db.set_value(QUEUE, row["name"], {"status": "On Hold"}, update_modified=False)
            moved += 1

    if moved:
        frappe.db.commit()
        if not _int(frappe.db.get_single_value(SETTINGS, "queue_hold_notified")):
            _set("queue_hold_notified", 1)
            frappe.db.commit()
            waiting = frappe.db.count(QUEUE, {"status": "On Hold"})
            notify_admins(
                "Magento changes are on hold",
                f"Magento has been unreachable for {hours} hours. {waiting} changes are waiting. "
                "Open the Magento Sync Queue and press Sync now once Magento is back.",
            )
    return moved


def notify_admins(subject, message):
    """One desk notification per enabled System Manager. Never raises."""
    try:
        holders = frappe.get_all(
            "Has Role",
            filters={"role": "System Manager", "parenttype": "User"},
            pluck="parent",
        ) or []
        users = frappe.get_all(
            "User",
            filters={"name": ["in", list(set(holders))], "enabled": 1, "user_type": "System User"},
            pluck="name",
        ) if holders else []
        for user in users:
            if user in ("Administrator", "Guest"):
                continue
            frappe.get_doc({
                "doctype": "Notification Log",
                "subject": subject,
                "email_content": message,
                "for_user": user,
                "type": "Alert",
                "document_type": QUEUE,
            }).insert(ignore_permissions=True)
        frappe.db.commit()
    except Exception:
        try:
            frappe.log_error(frappe.get_traceback(), "Connector: Sync Queue notification failed")
        except Exception:
            pass
