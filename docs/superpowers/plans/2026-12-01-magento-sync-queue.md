# Magento Sync Queue Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every change the connector sends to Magento goes through one durable queue that retries through an outage for 24 hours (configurable), then holds the rows until a person presses "Sync now".

**Architecture:** A new doctype, Magento Sync Queue, holds one row per pending change. Hooks and scheduled jobs only add rows. One worker (`queue_worker.process_queue`) takes due rows, calls the existing push functions (changed to raise on failure), and sorts each failure into outage or rejection. Outage state lives in hidden Magento Settings fields so it survives a cache flush.

**Tech Stack:** Python 3.11+, Frappe framework (doctypes, `frappe.enqueue`, scheduler cron), `requests`, `unittest` + `unittest.mock` run with pytest, Frappe desk JS.

**Spec:** `docs/superpowers/specs/2026-12-01-magento-sync-queue-design.md` — read it before any task. This plan names files, signatures and values; the spec says why.

## Global Constraints

- Repo root for every path and command: `c:\Users\Joe\Documents\Github\Extensions\ERPNext\magento_connector`. Ignore `.kilo/` (stale copy).
- Work on branch `feat/magento-sync-queue`, created from `main`. Do not push; a pre-push hook bumps the version.
- Before reading, grepping or globbing source files, orient with the knowledge graph: `graphify query "<question>"` (or `graphify explain "<concept>"`) from the repo root. After changing code, run `graphify update .`.
- Tests are pure unit tests: they patch `<module>.frappe` with a `MagicMock`, as every file in `connector/tests/` does. No bench, no database. Run with `python -m pytest connector/tests -q`.
- No change to the Magento module. No change to product payload building.
- A doc-event hook must never raise and must never call Magento. It only writes a queue row.
- Whitelisted functions call `connector.security.permissions.require_admin()` first.
- Exact values from the spec:
  - Retry window default 24 hours, minimum 1. Settings field `queue_retry_hours`.
  - Rejection retries: after 5 minutes, then 20 minutes; third rejection → Needs Attention.
  - Magento check intervals while down: 5, 10, 20, 40, then 60 minutes.
  - Worker scheduled every 5 minutes.
  - States: `Queued`, `Retrying`, `On Hold`, `Needs Attention`.
  - Task types: `Product Push`, `Product Disable`, `Product Remove`, `Stock Push`, `Attribute Values`, `Order Status`, `Order Comment`, `Order Cancel`.
  - Magento order states that block a status change: `complete`, `closed`, `canceled`.
- User-facing copy is fixed where this plan quotes it.

## Review Focus

Conditions the spec implies that are most likely to bite, each pinned by a test in the task named:

1. A worker process dies while sending a row → the row is sent again by a later run, not stuck forever (Task 5, `test_stale_claim_is_taken_again`).
2. An Item is renamed or deleted while its push row waits → the row is dropped with a Skipped log, not retried forever (Task 6, `test_push_row_for_missing_item_is_dropped`).
3. Sync is switched off while rows wait → the worker sends nothing and changes no row (Task 5, `test_worker_idle_when_sync_disabled`).
4. A new update arrives for an order whose earlier row is On Hold → the new row is not sent ahead of it (Task 5, `test_later_order_row_waits_behind_on_hold_row`).
5. "Sync now" pressed twice, or while the worker is running → no row is sent twice and no error (Task 10, `test_sync_now_twice_is_harmless`).

---

## File map

| File | Responsibility |
|---|---|
| `connector/tests/conftest.py` (new) | Stub `frappe` when it is not installed, so tests run on any machine |
| `connector/api/magento_client.py` | Error kinds, no-retry POSTs, `ping`, order comment helpers |
| `connector/connector/doctype/magento_sync_queue/` (new) | The queue doctype + list view JS |
| `connector/sync/sync_queue.py` (new) | Add / replace / drop rows; outage state; hold rule; kick the worker |
| `connector/sync/queue_worker.py` (new) | Worker loop, failure sorting, handler table |
| `connector/sync/queue_actions.py` (new) | Whitelisted Sync now / Retry / Discard / summary |
| `connector/sync/product_sync.py`, `status_sync.py`, `inventory_sync.py`, `attribute_sync.py` | Strict handlers; hooks add rows; old scheduling removed |
| `connector/tasks.py`, `connector/hooks.py` | Worker cron; removed retry task |
| `connector/connector/doctype/magento_settings/*`, `connector/public/js/*` | Setting, notice, buttons |

---

### Task 1: Tests run without Frappe installed

Frappe is not installed on the development machine, so `python -m pytest connector/tests` fails at import today. The tests only need `frappe` to be importable; they replace it with mocks.

**Files:**
- Create: `connector/tests/conftest.py`

**Interfaces:**
- Produces: a `frappe` stub in `sys.modules` (only when the real one is missing) exposing `frappe.whitelist` (pass-through decorator, with or without arguments), `frappe.model.document.Document`, `frappe.utils` (`now_datetime`, `add_to_date`, `get_datetime`), `frappe.utils.background_jobs.is_job_enqueued`, and exception classes `PermissionError`, `DoesNotExistError`, `DuplicateEntryError`, `ValidationError`.

- [ ] **Step 1: Create the branch**

Run: `git checkout -b feat/magento-sync-queue`

- [ ] **Step 2: Record the failing baseline**

Run: `python -m pytest connector/tests -q`
Expected: collection errors / failures with `ModuleNotFoundError: No module named 'frappe'`.

- [ ] **Step 3: Write `connector/tests/conftest.py`**

`try: import frappe` / `except ImportError:` build the stub with `types.ModuleType` and register `frappe`, `frappe.model`, `frappe.model.document`, `frappe.utils`, `frappe.utils.background_jobs`. Any attribute a module reads at import time that is missing surfaces in step 4; add it to the stub.

- [ ] **Step 4: Run the suite**

Run: `python -m pytest connector/tests -q`
Expected: no `ModuleNotFoundError`. Record the pass/fail counts in the commit message. Failures that remain are pre-existing; list their names in the commit body and do not fix them here.

- [ ] **Step 5: Commit**

```bash
git add connector/tests/conftest.py
git commit -m "test: run connector unit tests without Frappe installed"
```

---

### Task 2: Client — error kinds, no-repeat POSTs, ping, order helpers

**Files:**
- Modify: `connector/api/magento_client.py`
- Test: `connector/tests/test_magento_client.py` (add class `TestErrorKinds`, `TestNoRepeatPosts`, `TestOrderHelpers`)

**Interfaces:**
- Produces:
  - `MagentoAPIError(message, status_code=None, response_body=None, not_configured=False)`
  - `MagentoAPIError.is_unavailable -> bool` — True when `not_configured`, or `status_code` is `None`, `401`, `403`, `429`, or `>= 500`.
  - `MagentoAPIError.unavailable_reason -> str` — `"not_configured"`, `"credentials"` (401/403), `"unreachable"` (everything else unavailable), `""` when not unavailable.
  - `MagentoClient._request(..., retry_on_error=True)` and `MagentoClient.post(endpoint, data=None, retry_on_error=True)`.
  - `MagentoClient.ping() -> None` — one GET with `timeout=(5, 10)`, `retry_on_error=False`, to the endpoint `MagentoSettings.test_connection` uses (`magento_settings.py:390`); raises `MagentoAPIError` on failure.
  - `MagentoClient.order_has_comment(order: dict, comment: str) -> bool` — exact text match (after `.strip()`) against `order["status_histories"][*]["comment"]`.
  - `update_order_status`, `add_order_comment`, `cancel_order` post with `retry_on_error=False`.
  - `update_order_status` falls back to `/orders/{id}/comments` only when the custom endpoint returns 404; any other error is re-raised.

- [ ] **Step 1: Write the failing tests**

```python
class TestErrorKinds(unittest.TestCase):
    def test_kinds(self):
        from connector.api.magento_client import MagentoAPIError as E
        cases = [  # (kwargs, is_unavailable, reason)
            ({}, True, "unreachable"),
            ({"status_code": 503}, True, "unreachable"),
            ({"status_code": 500}, True, "unreachable"),
            ({"status_code": 429}, True, "unreachable"),
            ({"status_code": 401}, True, "credentials"),
            ({"status_code": 403}, True, "credentials"),
            ({"not_configured": True}, True, "not_configured"),
            ({"status_code": 400}, False, ""),
            ({"status_code": 404}, False, ""),
            ({"status_code": 422}, False, ""),
        ]
        for kwargs, unavailable, reason in cases:
            err = E("x", **kwargs)
            self.assertEqual((err.is_unavailable, err.unavailable_reason), (unavailable, reason), kwargs)
```

Further tests, same style as the existing `TestMagentoClient` (it builds a client with patched `frappe` and a mocked `session`):
- `test_missing_url_and_missing_token_are_not_configured` — constructing the client with an empty URL, a relative URL, or integration-token mode with no token raises with `not_configured is True`.
- `test_token_fetch_network_error_is_magento_api_error` — `requests.post` raising `requests.ConnectionError` during `_get_or_refresh_admin_token` surfaces as `MagentoAPIError` with `status_code is None`.
- `test_post_without_retry_calls_session_once_on_timeout` — `session.request` raises `requests.Timeout`; `client.post("/x", retry_on_error=False)` raises `MagentoAPIError` and `session.request.call_count == 1`.
- `test_default_post_still_retries` — same setup, default arg, `call_count == 3`.
- `test_order_status_does_not_fall_back_on_500` — custom endpoint raises `MagentoAPIError(status_code=500)`; `update_order_status` raises it and never posts to `/orders/77/comments`.
- `test_order_status_falls_back_on_404` — custom endpoint 404 → one POST to `/orders/77/comments`.
- `test_order_has_comment` — True for a matching history entry with surrounding whitespace, False for a different text and for an order with no `status_histories`.

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest connector/tests/test_magento_client.py -q`
Expected: the new tests FAIL (`TypeError: unexpected keyword 'not_configured'`, attribute errors).

- [ ] **Step 3: Implement the interfaces above in `connector/api/magento_client.py`**

With `retry_on_error=False`, the inner attempt loop makes one attempt for `requests.RequestException`; 429 handling is unchanged. Update the existing `update_order_status` test if it asserted the old fall-back-on-any-error behaviour.

- [ ] **Step 4: Run to verify they pass**

Run: `python -m pytest connector/tests/test_magento_client.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add connector/api/magento_client.py connector/tests/test_magento_client.py
git commit -m "feat(client): classify Magento errors and stop repeating order POSTs"
```

---

### Task 3: Queue doctype and settings fields

**Files:**
- Create: `connector/connector/doctype/magento_sync_queue/__init__.py`, `magento_sync_queue.json`, `magento_sync_queue.py`
- Modify: `connector/connector/doctype/magento_settings/magento_settings.json`
- Modify: `connector/connector/doctype/magento_product_map/magento_product_map.json`
- Test: `connector/tests/test_sync_queue.py` (new; class `TestDoctypeDefinition`)

**Interfaces:**
- Produces doctype **Magento Sync Queue** (module `Connector`, `autoname: "hash"`, `in_create: 1`, `track_changes: 0`, title field `reference_name`, sort `queued_at asc`), fields:

| fieldname | type | notes |
|---|---|---|
| `task_type` | Select | the eight task types, `reqd`, `in_list_view`, `in_standard_filter` |
| `status` | Select | `Queued\nRetrying\nOn Hold\nNeeds Attention`, default `Queued`, `in_list_view`, `in_standard_filter`, `search_index` |
| `reference_doctype` | Data | |
| `reference_name` | Data | `in_list_view` |
| `replace_key` | Data | `search_index`, hidden |
| `group_key` | Data | `search_index`, hidden |
| `priority` | Int | hidden; lower is sent first |
| `details` | Code (JSON) | read only |
| `queued_at` | Datetime | `search_index` |
| `attempts` | Int | `in_list_view` |
| `first_failed_at`, `last_tried_at` | Datetime | |
| `next_try_at` | Datetime | `search_index`, `in_list_view` |
| `last_error` | Small Text | `in_list_view` |
| `claimed_at` | Datetime | hidden |
| `changed_while_sending` | Check | hidden |

  All fields read only. Permissions: System Manager `read`, `write`, `delete`; no `create`.
- Produces Magento Settings fields, in a new section "Sync Queue" after `logging_section`: `queue_retry_hours` (Int, default `24`, label "Automatic retry window (hours)", description "How long changes are retried automatically while Magento is unreachable. After this they wait for Sync now."), and hidden read-only state fields `magento_down_since` (Datetime), `magento_down_reason` (Data), `magento_last_check_at` (Datetime), `magento_check_count` (Int), `queue_hold_notified` (Check).
- Magento Product Map: `retry_count` and `last_failed_at` set `hidden: 1` (columns stay).

- [ ] **Step 1: Write the failing test**

`TestDoctypeDefinition` loads the three JSON files with `json.load` and asserts: the queue's `task_type` options equal the eight task types in the order listed in Global Constraints; `status` options equal the four states with default `Queued`; `replace_key`, `group_key`, `status`, `next_try_at`, `queued_at` have `search_index == 1`; no permission row has `create`; settings has `queue_retry_hours` with default `"24"` and the five state fields hidden; product map `retry_count` and `last_failed_at` are hidden.

- [ ] **Step 2: Run to verify it fails**

Run: `python -m pytest connector/tests/test_sync_queue.py -q`
Expected: FAIL (`FileNotFoundError`).

- [ ] **Step 3: Create the doctype files and edit the two JSON files**

Copy the structure (keys, `field_order`, `doctype`, `module`, `engine`) from `magento_sync_log.json`. `magento_sync_queue.py` holds `class MagentoSyncQueue(Document): pass`. Also add `validate` to `MagentoSettings` (`magento_settings.py:24`) raising `frappe.throw("Automatic retry window must be at least 1 hour.")` when `queue_retry_hours` is set and below 1.

- [ ] **Step 4: Run to verify it passes**

Run: `python -m pytest connector/tests/test_sync_queue.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add connector/connector/doctype connector/tests/test_sync_queue.py
git commit -m "feat(queue): Magento Sync Queue doctype and retry window setting"
```

---

### Task 4: Queue rows and outage state (`sync_queue.py`)

**Files:**
- Create: `connector/sync/sync_queue.py`
- Test: `connector/tests/test_sync_queue.py` (classes `TestEnqueue`, `TestOutageState`, `TestHoldRule`)

**Interfaces:**
- Consumes: Task 3 fields.
- Produces (all in `connector.sync.sync_queue`):

```python
QUEUE = "Magento Sync Queue"
ORDER_TASKS = ("Order Status", "Order Comment", "Order Cancel")
PRIORITY_ORDER, PRIORITY_EVENT, PRIORITY_SCHEDULED = 10, 20, 30   # +0 template, +1 other, for Product Push
WORKER_JOB_ID = "connector_sync_queue_worker"
CLAIM_STALE_SECONDS = 900
DEFAULT_RETRY_HOURS = 24
CHECK_INTERVALS_MIN = (5, 10, 20, 40, 60)

def enqueue_task(task_type, reference_doctype, reference_name, *, replace_key=None,
                 group_key=None, details=None, scheduled=False, is_template=False,
                 kick=True) -> str | None      # row name, or None when left untouched
def enqueue_scheduled_bulk(task_type, reference_doctype, entries) -> int
    # entries: list of (reference_name, replace_key, is_template); skips keys that already have a row; returns rows added
def drop_tasks(replace_keys) -> int            # delete rows with these keys that are not being sent
def kick_worker() -> None
def is_worker_running() -> bool
def retry_window_hours() -> int                # settings value, >= 1, default 24
def get_outage() -> dict | None                # {"since", "reason", "last_check_at", "check_count"} or None
def mark_down(reason: str, now=None) -> None   # no-op on "since" when already down; updates reason
def record_failed_check(now=None) -> None      # last_check_at = now, check_count += 1
def clear_down() -> None                       # clears the five state fields incl. queue_hold_notified
def check_due(outage: dict, now) -> bool
def apply_hold(outage: dict, now) -> int       # rows moved to On Hold
def notify_admins(subject: str, message: str) -> None
```

Rules the tests pin:
- `enqueue_task` with a `replace_key` that has an existing row, `scheduled=False`: updates that row — `task_type`, `reference_*`, `details`, `priority` replaced; `status="Queued"`, `attempts=0`, `next_try_at=None`, `first_failed_at=None`, `last_error=""`, `queued_at=now`. If the row's `claimed_at` is set and newer than `CLAIM_STALE_SECONDS`, it also sets `changed_while_sending=1`. Returns the existing name.
- Same key, `scheduled=True`: leaves the row untouched, returns `None`.
- No `replace_key` (order tasks): always inserts. `priority = PRIORITY_ORDER`.
- `priority` for Product Push: event 20 (template) / 21; scheduled 30 / 31. Other non-order tasks: 21 event, 31 scheduled.
- `details` is stored as `json.dumps(details or {})`.
- Insert uses `ignore_permissions=True` and does **not** commit (the caller's transaction owns the row).
- `kick_worker` calls `frappe.enqueue("connector.sync.queue_worker.process_queue", queue="long", timeout=1800, job_id=WORKER_JOB_ID, deduplicate=True, enqueue_after_commit=True)`, and does nothing while `get_outage()` is not `None`. `enqueue_task(kick=True)` calls it.
- `check_due`: interval is `CHECK_INTERVALS_MIN[min(check_count, 4)]` minutes after `last_check_at` (or after `since` when no check has run).
- `apply_hold`: rows with status `Queued` or `Retrying` whose `max(outage["since"], queued_at)` is more than `retry_window_hours()` before `now` become `On Hold`. The first time this moves any row in an outage (`queue_hold_notified` falsy) it sets `queue_hold_notified=1` and calls `notify_admins` with subject `"Magento changes are on hold"` and message `"Magento has been unreachable for {hours} hours. {n} changes are waiting. Open the Magento Sync Queue and press Sync now once Magento is back."` where `n` is the count of all On Hold rows.
- `notify_admins` inserts one `Notification Log` (type `Alert`) per enabled user holding `System Manager`; it never raises.
- State is written with `frappe.db.set_single_value("Magento Settings", ...)` and read with `frappe.db.get_single_value`.

- [ ] **Step 1: Write the failing tests**

All patch `connector.sync.sync_queue.frappe`. Test names and what each asserts:

- `TestEnqueue.test_new_row_inserted_without_commit` — `frappe.new_doc` called with `QUEUE`; `doc.insert` called once with `ignore_permissions=True`; `frappe.db.commit.assert_not_called()`.
- `test_event_replaces_existing_row` — existing row found; `frappe.db.set_value` called with the reset values listed above; `frappe.new_doc.assert_not_called()`.
- `test_scheduled_leaves_existing_row` — returns `None`; no `set_value`, no `new_doc`.
- `test_replace_while_sending_sets_flag` — existing row with `claimed_at = now - 10s` → the update dict contains `changed_while_sending == 1`.
- `test_order_task_always_inserts_with_priority_10`.
- `test_priorities` — table of `(task_type, scheduled, is_template) → priority`: `("Product Push", False, True) → 20`, `("Product Push", False, False) → 21`, `("Product Push", True, True) → 30`, `("Stock Push", True, False) → 31`, `("Order Cancel", False, False) → 10`.
- `test_kick_skipped_while_down` — `get_outage` patched to return a dict → `frappe.enqueue.assert_not_called()`.
- `test_bulk_skips_existing_keys` — three entries, one key already present → returns `2`.
- `TestOutageState.test_mark_down_keeps_first_since` — second `mark_down` does not write `magento_down_since` again.
- `test_check_due_schedule` — with `since = T`, `check_count`/`last_check_at` pairs: `(0, None)` due at `T+5min`, not at `T+4min`; `(1, T+5)` due at `T+15`; `(2, T+15)` due at `T+35`; `(3, T+35)` due at `T+75`; `(4, T+75)` due at `T+135`; `(9, X)` due at `X+60`.
- `TestHoldRule.test_rows_past_window_go_on_hold` — window 24; outage since `T`; rows queued at `T-1h`, `T+2h`; at `now = T+25h` only the first moves; at `T+27h` both.
- `test_window_setting_is_honoured` — `queue_retry_hours = 2` → row moves at `T+2h01m`.
- `test_window_floor` — setting `0` or `None` → `retry_window_hours() == 24`; setting `-3` → `24`.
- `test_notifies_once_per_outage` — two `apply_hold` calls that each move rows → `notify_admins` called once.

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest connector/tests/test_sync_queue.py -q`
Expected: FAIL (`ModuleNotFoundError: connector.sync.sync_queue`).

- [ ] **Step 3: Implement `connector/sync/sync_queue.py` to the interface and rules above**

- [ ] **Step 4: Run to verify they pass**

Run: `python -m pytest connector/tests/test_sync_queue.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add connector/sync/sync_queue.py connector/tests/test_sync_queue.py
git commit -m "feat(queue): queue rows, outage state and hold rule"
```

---

### Task 5: The worker (`queue_worker.py`)

**Files:**
- Create: `connector/sync/queue_worker.py`
- Test: `connector/tests/test_queue_worker.py` (new)

**Interfaces:**
- Consumes: Task 2 (`is_unavailable`, `unavailable_reason`, `ping`), Task 4 (everything).
- Produces (in `connector.sync.queue_worker`):

```python
class TaskNoLongerApplies(Exception): ...        # handler: drop the row, Skipped log
class TaskDeferred(Exception):                    # handler: try again shortly, no attempt counted
    def __init__(self, seconds=60): ...

REJECTION_BACKOFF_MIN = (5, 20)     # third rejection -> Needs Attention
MAX_REJECTIONS = 3
BATCH_SIZE = 50
TIME_BUDGET_SECONDS = 1500          # job timeout is 1800

HANDLERS: dict[str, Handler]        # filled by register_handler; Tasks 6-9 register theirs
def register_handler(task_type, send, on_rejected=None) -> None
    # send(row: dict, client: MagentoClient) -> None ; on_rejected(row: dict, exc: Exception) -> None
def process_queue(time_budget_seconds=TIME_BUDGET_SECONDS) -> dict
    # {"sent": n, "dropped": n, "rejected": n, "outage": bool}
def confirm_outage(exc) -> bool     # True = real outage (marked down); False = Magento answered
```

`row` passed to handlers is a dict of the queue row with `details` already parsed to a dict.

The loop, in order:
1. Return at once if `is_magento_sync_enabled()` is false.
2. If `get_outage()`: call `apply_hold`. If no row is `Queued`/`Retrying`, return. If not `check_due`, return. Otherwise build a client and `ping()`: on failure `record_failed_check()` and return; on success `clear_down()`.
3. Build one `MagentoClient` for the run. If construction raises, treat the error as a failure with no row: `confirm_outage(exc)` is skipped and `mark_down(reason)` is called directly when `exc.is_unavailable`; return. A constructor error that is not `is_unavailable` (for example a 400 from the admin-token request) is marked down with reason `"credentials"`, since no row can be sent without a client.
4. Fetch due rows in pages of `BATCH_SIZE`, ordered `priority asc, queued_at asc`: status in (`Queued`, `Retrying`), `next_try_at` empty or `<= now`, `claimed_at` empty or older than `CLAIM_STALE_SECONDS`. Loop until a page comes back empty or the time budget is used.
5. Per row: skip it if an older row (smaller `queued_at`) with the same non-empty `group_key` exists in any state. Claim it (`claimed_at=now`, commit). Call the handler.
6. Outcomes:
   - success → if `changed_while_sending` is set on re-read: clear the flag and claim, keep the row `Queued`; else delete the row. Commit.
   - `TaskNoLongerApplies` → delete the row, `create_log(operation=row["task_type"], status="Skipped", ...)`.
   - `TaskDeferred` → `next_try_at = now + seconds`, clear claim, attempts unchanged.
   - `MagentoAPIError` with `is_unavailable` → `confirm_outage(exc)`. True: clear the claim, set every `Queued` row to `Retrying`, stop the run. False: handle as a rejection.
   - any other exception → rejection.
7. Rejection: `attempts += 1`, `last_tried_at = now`, `first_failed_at` set if empty, `last_error` truncated to 2000 chars, clear claim. If `attempts >= MAX_REJECTIONS`: `status = "Needs Attention"`, `next_try_at = None`. Else `status = "Queued"`, `next_try_at = now + REJECTION_BACKOFF_MIN[attempts - 1]` minutes. Then call the handler's `on_rejected(row, exc)` if set, inside a try/except.
8. `confirm_outage(exc)`: when `exc.unavailable_reason == "not_configured"` → `mark_down("not_configured")`, return True. Otherwise `ping()` with a fresh client: raises → `mark_down(exc.unavailable_reason)`, return True; succeeds → return False.
9. A handler that is missing for a task type is a rejection with error `"No handler for task type <type>"`.

- [ ] **Step 1: Write the failing tests**

Tests patch `connector.sync.queue_worker.frappe`, the `sync_queue` functions the worker imports, and `MagentoClient`; they register fake handlers in a `setUp` that swaps `HANDLERS` for a fresh dict. Use a small helper `_rows(*dicts)` that makes `frappe.get_all` return one page then `[]`.

- `test_success_deletes_row`
- `test_success_with_changed_flag_keeps_row_queued`
- `test_no_longer_applies_deletes_and_logs_skipped`
- `test_deferred_sets_next_try_without_attempt` — `TaskDeferred(60)` → `next_try_at == now + 60s`, `attempts` not written.
- `test_first_rejection_retries_in_5_minutes` — handler raises `MagentoAPIError("bad", 400)` → `attempts=1`, `status="Queued"`, `next_try_at == now + 5min`.
- `test_second_rejection_retries_in_20_minutes`
- `test_third_rejection_needs_attention` — row with `attempts=2` → `status="Needs Attention"`, `next_try_at is None`.
- `test_unexpected_exception_is_a_rejection` — handler raises `ValueError`.
- `test_on_rejected_callback_called_and_cannot_break_worker` — callback raises; worker still finishes.
- `test_outage_confirmed_stops_run` — two rows; first handler raises `MagentoAPIError("x")` (no status); `ping` raises → `mark_down("unreachable")` called, second handler never called, first row's `attempts` not written, result `outage is True`.
- `test_outage_marks_waiting_rows_retrying`
- `test_per_row_403_is_a_rejection_when_magento_answers` — handler raises `MagentoAPIError("acl", 403)`; `ping` succeeds → `mark_down` not called, row gets `attempts=1`, second row is still sent.
- `test_not_configured_marks_down_without_ping` — client constructor raises `MagentoAPIError("no url", not_configured=True)` → `mark_down("not_configured")`, `ping` never called.
- `test_down_and_check_not_due_sends_nothing`
- `test_down_and_check_fails_records_check` — `record_failed_check` called, no handler called.
- `test_down_and_check_passes_clears_and_drains`
- `test_down_with_only_on_hold_rows_does_not_ping`
- `test_apply_hold_called_each_run_while_down`
- `test_order_rows_first` — rows with priorities 31, 21, 10 are handled in order 10, 21, 31 (assert the `order_by` passed to `get_all` is `"priority asc, queued_at asc"`).
- `test_later_order_row_waits_behind_on_hold_row` — row with `group_key="77"`; an older row with the same key exists → handler not called, row untouched.
- `test_stale_claim_is_taken_again` — assert the due-row filter accepts `claimed_at` older than `CLAIM_STALE_SECONDS` (inspect the filters passed to `get_all`), and a row with `claimed_at = now - 901s` is handled.
- `test_worker_idle_when_sync_disabled` — `is_magento_sync_enabled` False → no `get_all`, no `set_value`, no client built.
- `test_time_budget_stops_between_rows` — `time.monotonic` patched to jump past the budget after the first row → second handler not called.
- `test_missing_handler_is_a_rejection`

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest connector/tests/test_queue_worker.py -q`
Expected: FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Implement `connector/sync/queue_worker.py` to the interface and loop above**

Stock Push successes are counted in the run and written as one `create_log(operation="Inventory Push", status="Success", doctype_name="Bin", document_name="Bulk Sync", response_payload={"updated": n})` at the end, as the stock job does today; the stock handler itself logs nothing on success.

- [ ] **Step 4: Run to verify they pass**

Run: `python -m pytest connector/tests/test_queue_worker.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add connector/sync/queue_worker.py connector/tests/test_queue_worker.py
git commit -m "feat(queue): worker with outage and rejection handling"
```

---

### Task 6: Product push, disable and removal through the queue

**Files:**
- Modify: `connector/sync/product_sync.py`
- Modify: `connector/public/js/item.js:17-38`
- Test: `connector/tests/test_product_sync.py`, `connector/tests/test_selected_items.py`, `connector/tests/test_push_security.py`

**Interfaces:**
- Consumes: `sync_queue.enqueue_task`, `enqueue_scheduled_bulk`, `drop_tasks`, `kick_worker`; `queue_worker.register_handler`, `TaskNoLongerApplies`, `TaskDeferred`.
- Produces (in `connector.sync.product_sync`):

```python
def product_key(item_code) -> str            # "product:<item_code>"
def stock_key(item_code) -> str              # "stock:<item_code>"  (used by Task 8 too)
def push_item_strict(item_code, client=None) -> dict
    # the push; raises on any Magento failure; TaskNoLongerApplies when the item is gone,
    # sync is off for it, or it is not eligible; TaskDeferred(60) when the item lock is busy
def record_push_failure(item_code, exc, payload=None) -> None
    # map status "Failed", Item.magento_sync_error, Failed sync log; no retry_count
def disable_in_magento(item_code, strict=False)
def remove_from_magento(item_code, magento_product_id=None, magento_sku=None, strict=False)
def push_item_to_magento(item_code) -> dict  # whitelisted button; unchanged signature
    # returns {"success": True, ...} | {"success": False, "error": str, "queued": bool}
```

- Handlers registered at import of `product_sync` (bottom of the file):
  - `"Product Push"` → `push_item_strict(row["reference_name"], client)`, `on_rejected` → `record_push_failure`.
  - `"Product Disable"` → `disable_in_magento(item_code, strict=True)`.
  - `"Product Remove"` → `remove_from_magento(item_code, details.get("magento_product_id"), details.get("magento_sku"), strict=True)`; raises `TaskNoLongerApplies` first if the Item exists, has `sync_to_magento` ticked, is enabled and is eligible.

Behaviour changes:
- `_enqueue_product_sync(item_code, mode, details=None)` writes a queue row: mode `push`/`disable`/`remove` → task `Product Push`/`Product Disable`/`Product Remove`, `replace_key=product_key(item_code)`, `is_template=bool(has_variants)` for pushes. For `disable` and `remove` it also calls `drop_tasks([stock_key(item_code)])`. `_enqueue_product_job` is deleted.
- `on_item_trash` passes `details={"magento_product_id": ..., "magento_sku": ...}`.
- `push_item_strict` is today's `_push_item_to_magento_unlocked` body with the `except` removed and three ordering changes: `upsert_map(status="Synced")`, the Item field update and the Success log now run **after** `update_product_global_scope` and `_link_variant_to_configurable`; both of those raise on failure. `update_product_global_scope` and `_link_variant_to_configurable` get a `strict` path that re-raises (find their swallowing `except` at `magento_client.py:257-271` and `product_sync.py:1029-1053`). `_pull_magento_data_for_item` stays best-effort. For a disabled Item that still has a map, `push_item_strict` calls `disable_in_magento(item_code, strict=True)` and returns.
- `strict=True` in `disable_in_magento` / `remove_from_magento`: a Magento failure other than 404 raises after the best-effort "set status 2" attempt; the map is not deleted and no Success log is written. In `remove_from_magento`, a delete refused with a non-outage error followed by a successful disable counts as success, as today.
- `push_item_to_magento` (button): calls `push_item_strict` under the lock; on `MagentoAPIError` with `is_unavailable` it adds an event Product Push row and returns `{"success": False, "queued": True, "error": str(exc)}`; on other errors calls `record_push_failure` and returns `{"success": False, "queued": False, "error": ...}`.
- `full_product_sync()` becomes: get `_get_items_needing_full_sync()`, `enqueue_scheduled_bulk("Product Push", "Item", [(code, product_key(code), is_template)])`, `kick_worker()`. In `_get_items_needing_full_sync` the `Failed` branch no longer looks at `retry_count`; every Failed item is returned.
- `cleanup_disabled_items_from_magento()` adds scheduled `Product Disable` rows for the same SQL result; `_run_batch_disabled_cleanup` is deleted.
- Deleted: `MAX_RETRIES`, `_backoff_minutes`, `_handle_push_failure`, `_run_batch_product_sync`, `retry_failed_product_sync`, `run_full_product_sync_chunk`, `_enqueue_full_sync_chunk`, `is_full_product_sync_running`, `_mark_full_sync_active`, `_clear_full_sync_active`, `_full_sync_cursor`, `_rotate_from_cursor`, and the `FULL_SYNC_*` constants. Update the module docstring to describe the queue. Find remaining callers with `graphify query "callers of is_full_product_sync_running retry_failed_product_sync run_full_product_sync_chunk"` and fix them here if they are in this file, or in Task 10 if in `tasks.py` / `magento_settings.py`.
- `item.js`: when `r.message.success === false`, show a red alert with `r.message.error`, or when `queued` is true an orange alert with the exact text `"Magento is unreachable. The change is queued and will be sent when Magento is back."`. The green "Item pushed to Magento." alert shows only when `success` is true.

- [ ] **Step 1: Write the failing tests**

New and changed tests in `connector/tests/test_product_sync.py` (patch style as in the file's existing classes):

- `test_item_save_adds_push_row` — `on_item_save` for an eligible item calls `enqueue_task` with `("Product Push", "Item", "ITEM-1")`, `replace_key="product:ITEM-1"`, and `frappe.enqueue` is never called from the hook.
- `test_item_save_disabled_adds_disable_row_and_drops_stock_row`
- `test_item_untick_adds_remove_row`
- `test_item_trash_row_carries_id_and_sku` — `details == {"magento_product_id": 55, "magento_sku": "ITEM-1"}`.
- `test_price_change_adds_push_row`
- `test_strict_push_raises_on_api_error` — `client.update_product` raises `MagentoAPIError("x", 503)` → `push_item_strict` raises it; `upsert_map` not called with `status="Synced"`.
- `test_strict_push_not_synced_when_global_scope_fails` — `update_product_global_scope` raises → raises; no `Synced` upsert, no Success log.
- `test_strict_push_not_synced_when_variant_link_fails`
- `test_push_row_for_missing_item_is_dropped` — `frappe.db.exists` False → `TaskNoLongerApplies`.
- `test_push_row_for_unticked_item_is_dropped`
- `test_push_defers_when_lock_busy` — lock `acquire()` returns False → `TaskDeferred`.
- `test_record_push_failure_sets_failed_without_retry_count` — `upsert_map` called with `status="Failed"` and no `retry_count` keyword.
- `test_button_queues_on_outage` — returns `{"success": False, "queued": True, ...}` and `enqueue_task` called.
- `test_button_reports_rejection_without_queueing`
- `test_remove_strict_raises_and_keeps_map_on_outage`
- `test_remove_strict_succeeds_when_delete_refused_but_disable_works`
- `test_remove_row_dropped_when_item_ticked_again`
- `test_disable_strict_raises_on_failure`
- `test_full_sync_seeds_rows_and_kicks_worker` — `enqueue_scheduled_bulk` receives one entry per item needing sync, templates flagged; `kick_worker` called once.
- `test_full_sync_includes_failed_items_past_old_limit` — map row `Failed` with `retry_count=99` is in the list.
- `test_cleanup_disabled_seeds_disable_rows`

Delete the tests of removed functions (`test_product_sync.py` around lines 673-790 — the `retry_failed_product_sync` and `run_full_product_sync_chunk` classes — and `test_selected_items.py:178`); replace the selected-items one with `test_full_sync_skips_unpicked_items_in_selected_only_groups` asserting the seed list. Update `test_push_security.py` and any test that asserted `frappe.enqueue` from a product hook.

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest connector/tests/test_product_sync.py connector/tests/test_selected_items.py connector/tests/test_push_security.py -q`
Expected: new tests FAIL (`ImportError: push_item_strict`, wrong calls).

- [ ] **Step 3: Implement the changes above in `connector/sync/product_sync.py` and `connector/public/js/item.js`**

- [ ] **Step 4: Run to verify they pass**

Run: `python -m pytest connector/tests/test_product_sync.py connector/tests/test_selected_items.py connector/tests/test_push_security.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add connector/sync/product_sync.py connector/api/magento_client.py connector/public/js/item.js connector/tests
git commit -m "feat(queue): product push, disable and removal go through the queue"
```

---

### Task 7: Order updates through the queue

**Files:**
- Modify: `connector/sync/status_sync.py`
- Modify: `connector/connector/doctype/magento_settings/magento_settings.py:1064` (`test_status_sync` calls `_push_processing_comment`; keep it working)
- Test: `connector/tests/test_sync_regressions.py` (`TestCancellationComments`), new `connector/tests/test_status_queue.py`

**Interfaces:**
- Consumes: `sync_queue.enqueue_task`, `drop_tasks`; `queue_worker.register_handler`, `TaskNoLongerApplies`; `MagentoClient.order_has_comment`, `get_order`.
- Produces (in `connector.sync.status_sync`):

```python
CLOSED_STATES = ("complete", "closed", "canceled")

def send_order_status(row, client) -> None    # task "Order Status"
def send_order_comment(row, client) -> None   # task "Order Comment"
def send_order_cancel(row, client) -> None    # task "Order Cancel"
```

Row shape for all three: `reference_doctype="Sales Order"`, `reference_name=<SO name>`, `group_key=str(magento_order_id)`, no `replace_key`, `details = {"magento_order_id": int, "comment": str, "source_doctype": str, "source_name": str, "expect_docstatus": 1 | 2}`.

Rules:
- The six hooks call `enqueue_task(...)` with those values in place of `frappe.enqueue`. Comment texts are unchanged. Sales Order submit, Delivery Note submit, Sales Invoice submit → `Order Status`; Delivery Note cancel, Sales Invoice cancel → `Order Comment`; Sales Order cancel → `Order Cancel`.
- `on_sales_order_cancel` first deletes any waiting `Order Status` row whose `details.source_doctype == "Sales Order"` and `details.source_name == doc.name` and that is not being sent, then adds the `Order Cancel` row.
- Every handler starts by reading `docstatus` of `details.source_doctype / source_name`; if it differs from `expect_docstatus` (or the document is gone) it raises `TaskNoLongerApplies`.
- `send_order_status`: `order = client.get_order(id)`. If `client.order_has_comment(order, comment)` → return (already sent). If `order.get("state")` or `order.get("status")` is in `CLOSED_STATES` → `client.add_order_comment(id, comment)` only; do **not** write `magento_order_status` on the Sales Order or the order map. Otherwise today's success path: `client.update_order_status(..., status="processing")`, mirror `processing` to the Sales Order and order map, Success log.
- `send_order_comment`: when `row["last_tried_at"]` is set, read the order and return if `order_has_comment`; first sends do no read. Then `client.add_order_comment`, Success log.
- `send_order_cancel`: `result = client.cancel_order(id)`; if `result is False` raise `MagentoAPIError("Magento refused to cancel order <id>.", status_code=409)`. Then today's success path.
- Handlers do not catch errors; the `try/except` blocks and `frappe.log_error` calls in the old job functions go. On rejection the worker's `on_rejected` for the three order tasks writes the Failed `Status Sync` log (one shared function `_log_status_failure(row, exc)`).
- `_push_processing_comment(sales_order, magento_order_id, comment)` stays as a thin non-raising wrapper for `test_status_sync` and the `push_order_status_to_magento` alias: it builds a row dict and a client, calls `send_order_status`, and on exception writes the Failed log and returns. `_push_order_comment` and `cancel_magento_order` are removed.

- [ ] **Step 1: Write the failing tests**

`connector/tests/test_status_queue.py`:

- `test_so_submit_adds_order_status_row` — asserts task type, `group_key="77"`, and the `details` dict exactly, with `expect_docstatus == 1`.
- `test_dn_submit_adds_one_row_per_magento_order`
- `test_si_cancel_adds_order_comment_row` — `expect_docstatus == 2`.
- `test_so_cancel_drops_waiting_submit_row_then_adds_cancel`
- `test_hooks_never_call_frappe_enqueue`
- `test_status_dropped_when_source_cancelled` — docstatus 2 with `expect_docstatus` 1 → `TaskNoLongerApplies`, no client call.
- `test_status_skipped_when_comment_already_in_history` — no POST made.
- `test_status_comment_only_when_order_complete` — for each of `complete`, `closed`, `canceled`: `add_order_comment` called once, `update_order_status` not called, `frappe.db.set_value` not called for `magento_order_status`.
- `test_status_sets_processing_for_open_order`
- `test_comment_first_send_does_not_read_order` — `get_order` not called.
- `test_comment_retry_skips_when_already_posted` — row with `last_tried_at` set and matching history → `add_order_comment` not called.
- `test_cancel_false_is_a_rejection` — `cancel_order` returns `False` → raises `MagentoAPIError` with `status_code == 409` and `is_unavailable is False`.
- `test_handlers_let_outage_errors_through` — `client.get_order` raises `MagentoAPIError("x")` → the same exception propagates from `send_order_status`.
- `test_handlers_registered` — `HANDLERS` has the three order task types after importing `status_sync`.

Rewrite `TestCancellationComments` in `test_sync_regressions.py`: `test_invoice_cancel_queues_comment_only_row` (asserts `enqueue_task` called with `"Order Comment"`) and `test_comment_handler_never_requests_processing` (calls `send_order_comment`).

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest connector/tests/test_status_queue.py connector/tests/test_sync_regressions.py -q`
Expected: FAIL (`ImportError: send_order_status`).

- [ ] **Step 3: Implement the changes in `connector/sync/status_sync.py`; repoint `test_status_sync` in `magento_settings.py` if it referenced a removed name**

- [ ] **Step 4: Run to verify they pass**

Run: `python -m pytest connector/tests/test_status_queue.py connector/tests/test_sync_regressions.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add connector/sync/status_sync.py connector/connector/doctype/magento_settings/magento_settings.py connector/tests
git commit -m "feat(queue): order updates go through the queue, never twice, never reopening closed orders"
```

---

### Task 8: Stock and attribute values through the queue

**Files:**
- Modify: `connector/sync/inventory_sync.py:126-248`
- Modify: `connector/sync/attribute_sync.py:362-521`
- Test: `connector/tests/test_inventory_v2.py`, `connector/tests/test_attribute_sync.py`

**Interfaces:**
- Consumes: `sync_queue.enqueue_task`, `enqueue_scheduled_bulk`, `kick_worker`; `queue_worker.register_handler`, `TaskNoLongerApplies`; `product_sync.stock_key`.
- Produces:

```python
# connector.sync.inventory_sync
def send_stock(row, client) -> None        # task "Stock Push"; reference_name = item_code
# connector.sync.attribute_sync
def attribute_key(item_attribute) -> str   # "attribute:<name>"
def sync_attribute_options(item_attribute, strict=False, client=None) -> dict
def send_attribute_values(row, client) -> None   # task "Attribute Values"
```

Rules:
- `sync_inventory()` keeps everything up to and including the `to_push` list, then calls `enqueue_scheduled_bulk("Stock Push", "Item", [(code, stock_key(code), False) for code, _ in to_push])` and `kick_worker()`. It builds no client and calls Magento nowhere.
- `send_stock`: raises `TaskNoLongerApplies` when the map row is missing or not `Synced`, the Item is missing or disabled, or Send Stock resolves to off (`_resolve_send_stock`). Reads the current quantity with `_get_available_qty([item_code], _get_stock_warehouses())`, calls `client.update_stock(sku, qty)`, then writes `last_pushed_qty` / `last_stock_push_on` on the map. Errors propagate. `on_rejected` writes the Failed `Inventory Push` log that the loop writes today.
- `sync_attribute_options(strict=True)`: after the existing `upsert_map(status="Failed")` and Failed log, re-raise the client/read error; and when any option failed, raise the last `MagentoAPIError` after the map and log are written. `strict=False` (the buttons at `attribute_sync.py:230`, `:301`, `:444`) behaves exactly as today. Per-option `except` widens to remember the last error.
- `send_attribute_values` calls `sync_attribute_options(row["reference_name"], strict=True, client=client)`; raises `TaskNoLongerApplies` when the result is `{"skipped": True, "reason": "not_mapped"}`.
- `on_item_attribute_save` adds an event row (`replace_key=attribute_key(name)`) in place of `frappe.enqueue`.
- `sync_all_mapped_attributes()` adds scheduled rows via `enqueue_scheduled_bulk("Attribute Values", "Item Attribute", ...)` and kicks the worker; it no longer calls `sync_attribute_options` itself.

- [ ] **Step 1: Write the failing tests**

`test_inventory_v2.py`:
- `test_job_seeds_rows_for_changed_items_only` — three mapped items, one unchanged → bulk call has two entries with keys `stock:<code>`; `MagentoClient` never constructed.
- `test_job_seeds_nothing_when_unchanged` — `enqueue_scheduled_bulk` not called.
- `test_send_stock_reads_quantity_at_send_time` — `_get_available_qty` returns `{"ITEM-1": 7.0}` → `client.update_stock("ITEM-1", 7.0)`, map updated with `last_pushed_qty == 7.0`.
- `test_send_stock_dropped_for_disabled_item`
- `test_send_stock_dropped_when_send_stock_off`
- `test_send_stock_dropped_when_map_not_synced`
- `test_send_stock_lets_errors_through`

Rework the existing `TestPushItemPrice` / stock-loop tests in that file that asserted direct `update_stock` calls from `sync_inventory`.

`test_attribute_sync.py`:
- `test_strict_raises_when_read_fails` — and the map is still set to `Failed` first.
- `test_strict_raises_when_an_option_fails_after_adding_the_others` — two new values, second raises → first was added, map/log written, then raises.
- `test_non_strict_unchanged` — same setup returns the dict with `failed == 1`, no raise.
- `test_attribute_save_adds_row`
- `test_hourly_job_seeds_rows`
- `test_send_attribute_values_dropped_when_unmapped`

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest connector/tests/test_inventory_v2.py connector/tests/test_attribute_sync.py -q`
Expected: new tests FAIL.

- [ ] **Step 3: Implement the changes**

- [ ] **Step 4: Run to verify they pass**

Run: `python -m pytest connector/tests/test_inventory_v2.py connector/tests/test_attribute_sync.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add connector/sync/inventory_sync.py connector/sync/attribute_sync.py connector/tests
git commit -m "feat(queue): stock and attribute values go through the queue"
```

---

### Task 9: Scheduler wiring

**Files:**
- Modify: `connector/tasks.py`
- Modify: `connector/hooks.py:92-124`
- Modify: `connector/sync/queue_worker.py` (handler loading)
- Test: `connector/tests/test_queue_worker.py` (class `TestWiring`)

**Interfaces:**
- Produces: `connector.tasks.process_sync_queue()`; `queue_worker.load_handlers()` which imports `product_sync`, `status_sync`, `inventory_sync`, `attribute_sync` so all eight handlers are registered; `process_queue` calls it first.

Changes:
- `hooks.py`: add cron `"*/5 * * * *": ["connector.tasks.process_sync_queue"]`; remove `"connector.tasks.retry_failed_product_sync"` from the `*/30` list.
- `tasks.py`: add `process_sync_queue()` — returns when Magento is disabled or `sync_queue.is_worker_running()`; otherwise enqueues `connector.sync.queue_worker.process_queue` on `queue="long"`, `timeout=1800`, `job_id=sync_queue.WORKER_JOB_ID`, `deduplicate=True`. Delete `retry_failed_product_sync`. `full_product_sync()` drops the `is_full_product_sync_running` / `magento_retry_failed_sync` check and just calls the sync function.

- [ ] **Step 1: Write the failing tests**

- `test_all_eight_task_types_have_handlers` — after `load_handlers()`, `set(HANDLERS) ==` the eight task types.
- `test_hooks_schedule_worker_every_5_minutes` — import `connector.hooks`; `"connector.tasks.process_sync_queue"` is in `scheduler_events["cron"]["*/5 * * * *"]`; `retry_failed_product_sync` appears nowhere in `scheduler_events`.
- `test_every_scheduled_path_resolves` — for each dotted path in `scheduler_events` and `doc_events`, `importlib` resolves the module and attribute.
- `test_process_sync_queue_skips_when_running`
- `test_process_sync_queue_enqueues_worker`

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest connector/tests/test_queue_worker.py -q -k Wiring`
Expected: FAIL.

- [ ] **Step 3: Implement**

- [ ] **Step 4: Run the whole suite**

Run: `python -m pytest connector/tests -q`
Expected: PASS, except the pre-existing failures recorded in Task 1.

- [ ] **Step 5: Commit**

```bash
git add connector/tasks.py connector/hooks.py connector/sync/queue_worker.py connector/tests
git commit -m "feat(queue): schedule the worker and retire the product retry task"
```

---

### Task 10: Sync now, Retry, Discard

**Files:**
- Create: `connector/sync/queue_actions.py`
- Modify: `connector/connector/doctype/magento_settings/magento_settings.py` (`trigger_full_product_sync` at `:519`, `diagnose_sync` at `:208`)
- Test: `connector/tests/test_queue_actions.py` (new), `connector/tests/test_permissions.py`

**Interfaces:**
- Consumes: `sync_queue.*`, `MagentoClient.ping`, `permissions.require_admin`.
- Produces (all `@frappe.whitelist()`, all call `require_admin()` first):

```python
def sync_now() -> dict
    # {"ok": True, "reset": n}  |  {"ok": False, "message": "Magento is still unreachable.", "reason": str}
def retry_rows(names) -> dict        # {"reset": n}
def discard_rows(names) -> dict      # {"discarded": n, "permanent": n_order_rows}
def get_queue_summary() -> dict
    # {"waiting": int, "on_hold": int, "needs_attention": int,
    #  "down_since": str | None, "down_reason": str, "retry_hours": int}
```

Rules:
- `sync_now`: build a client and `ping()`. On `MagentoAPIError` return the `ok: False` dict and change nothing (message is `"Magento connection is not configured."` for `not_configured`, `"Magento refused the connector's credentials."` for `credentials`, else `"Magento is still unreachable."`). On success: `clear_down()`; set every row whose status is `Retrying`, `On Hold` or `Needs Attention` to `Queued` with `attempts=0`, `next_try_at=None`, `queued_at=now`; commit; start the worker with `frappe.enqueue(... job_id=WORKER_JOB_ID, deduplicate=True)`.
- `retry_rows`: same reset for the named rows only; starts the worker. Rows being sent (fresh `claimed_at`) are skipped.
- `discard_rows`: deletes the named rows that are not being sent and writes one Skipped sync log per row with `error_message="Discarded by <user>"`. `names` arrives as a JSON string from the desk; parse with `frappe.parse_json`.
- `waiting` in the summary counts `Queued` + `Retrying`.
- `trigger_full_product_sync` keeps its behaviour and message. `diagnose_sync`: replace any report line that used removed job ids or `retry_count` with the queue summary counts.

- [ ] **Step 1: Write the failing tests**

- `test_sync_now_resets_three_states_and_starts_worker` — assert the `set_value`/SQL filter covers exactly `Retrying`, `On Hold`, `Needs Attention`, `clear_down` called, `frappe.enqueue` called once with `job_id == "connector_sync_queue_worker"`.
- `test_sync_now_while_down_changes_nothing` — `ping` raises → returns `{"ok": False, "message": "Magento is still unreachable.", ...}`; no `set_value`, no `clear_down`, no `enqueue`.
- `test_sync_now_messages_by_reason` — the three messages above.
- `test_sync_now_twice_is_harmless` — two calls in a row both return `ok: True`; the second resets 0 rows; `frappe.enqueue` is called with `deduplicate=True` both times.
- `test_retry_rows_skips_rows_being_sent`
- `test_discard_writes_skipped_log_and_counts_order_rows` — two rows, one `Order Comment` → `{"discarded": 2, "permanent": 1}`.
- `test_discard_accepts_json_string`
- `test_summary_counts`
- In `test_permissions.py`: `test_queue_actions_require_admin` — each of the four functions calls `require_admin` (patch it to raise `PermissionError` and assert it propagates before any DB call).

- [ ] **Step 2: Run to verify they fail**

Run: `python -m pytest connector/tests/test_queue_actions.py connector/tests/test_permissions.py -q`
Expected: FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Implement `connector/sync/queue_actions.py` and the two settings edits**

- [ ] **Step 4: Run to verify they pass**

Run: `python -m pytest connector/tests/test_queue_actions.py connector/tests/test_permissions.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add connector/sync/queue_actions.py connector/connector/doctype/magento_settings/magento_settings.py connector/tests
git commit -m "feat(queue): Sync now, Retry and Discard"
```

---

### Task 11: Desk screens

No JS test harness exists in this repo; this task is checked by reading and by the owner on a live site.

**Files:**
- Create: `connector/connector/doctype/magento_sync_queue/magento_sync_queue_list.js`
- Create: `connector/connector/doctype/magento_sync_queue/magento_sync_queue.js`
- Modify: `connector/public/js/magento_settings.js` (buttons near `:947`, headline near `:270-287`)
- Modify: `connector/connector/workspace/connector/connector.json`
- Test: `connector/tests/test_sync_queue.py` (class `TestDeskFiles`)

**Interfaces:**
- Consumes: `connector.sync.queue_actions.sync_now`, `retry_rows`, `discard_rows`, `get_queue_summary`.

Behaviour:
- **List view** (`frappe.listview_settings["Magento Sync Queue"]`): `get_indicator` → Queued blue, Retrying orange, On Hold red, Needs Attention red (with the state as the label). `onload` adds a primary button **Sync now** and two bulk actions, **Retry** and **Discard**, through `listview.page.add_action_item`. `hide_name_column: true`.
- **Sync now** click: `frappe.call` the method with `freeze: true`, freeze message `"Checking Magento…"`. `ok` true → green alert `"{n} changes are being sent."` and refresh. `ok` false → red `msgprint` with the returned message.
- **Discard** confirm dialog, exact text: `"Discard {n} selected changes? Order updates are discarded for good. Product, stock and attribute changes come back at the next catch-up if the item still differs from Magento."`
- **Form** (`magento_sync_queue.js`): **Retry** and **Discard** buttons for the one row; after Discard go back to the list.
- **Magento Settings**: on `refresh`, call `get_queue_summary`. Show `frm.dashboard.set_headline_alert` (orange, or red when anything is On Hold) built from these exact sentences, joined by a space, each only when it applies, followed by a link "Open the queue" to `/app/magento-sync-queue`:
  - reason `unreachable`: `"Magento unreachable since {time}."`
  - reason `credentials`: `"Magento refused the connector's credentials since {time}."`
  - reason `not_configured`: `"Magento connection is not configured."`
  - `waiting > 0`: `"{n} changes waiting."`
  - `on_hold > 0`: `"{n} changes on hold. Press Sync now once Magento is back."`
  - `needs_attention > 0`: `"{n} changes need attention."`

  Do not clobber the existing headline at `:270-287`; if both apply, show the queue notice through `frm.set_intro` instead. Add a **Sync now** button in the same button group as "Sync All Products Now", wired like the list one.
- **Workspace**: add a link "Magento Sync Queue" (`link_to: "Magento Sync Queue"`, `type: "Link"`, `link_type: "DocType"`) next to the existing Magento Sync Log link, and a shortcut with the same target.

- [ ] **Step 1: Write the failing test**

`TestDeskFiles`:
- `test_workspace_links_to_queue` — `connector.json` parses and some entry in `links` and some entry in `shortcuts` has `link_to == "Magento Sync Queue"`.
- `test_list_js_calls_the_three_actions` — the list JS file text contains `"connector.sync.queue_actions.sync_now"`, `"connector.sync.queue_actions.retry_rows"`, `"connector.sync.queue_actions.discard_rows"`.
- `test_settings_js_reads_summary` — `magento_settings.js` contains `"connector.sync.queue_actions.get_queue_summary"`.

- [ ] **Step 2: Run to verify it fails**

Run: `python -m pytest connector/tests/test_sync_queue.py -q -k DeskFiles`
Expected: FAIL.

- [ ] **Step 3: Write the two JS files and make the two edits**

Follow the `frappe.call` / `add_custom_button` patterns already in `magento_settings.js`.

- [ ] **Step 4: Run to verify it passes, and syntax-check the JS**

Run: `python -m pytest connector/tests/test_sync_queue.py -q -k DeskFiles`
Expected: PASS.
Run: `node --check connector/connector/doctype/magento_sync_queue/magento_sync_queue_list.js && node --check connector/connector/doctype/magento_sync_queue/magento_sync_queue.js && node --check connector/public/js/magento_settings.js && node --check connector/public/js/item.js`
Expected: no output.

- [ ] **Step 5: Commit**

```bash
git add connector/connector/doctype/magento_sync_queue connector/public/js/magento_settings.js connector/connector/workspace connector/tests
git commit -m "feat(queue): queue list, settings notice and Sync now button"
```

---

### Task 12: Docs, graph, full run

**Files:**
- Modify: `README.md`
- Modify: module docstrings of `connector/sync/product_sync.py`, `status_sync.py`, `inventory_sync.py` where they still describe direct pushes

- [ ] **Step 1: Add a "Sync queue" section to `README.md`**

Cover, in plain words for the person running the site: what the queue is; the four states and what each means; the 24-hour setting; what Sync now, Retry and Discard do; that a deploy needs `bench --site <site> migrate` (new doctype and fields) and `bench restart` (new scheduled task); and that on the first hourly catch-up after the update every Pending or Failed product gets a queue row.

- [ ] **Step 2: Check nothing still references removed code**

Run: `graphify update .` then `graphify query "retry_failed_product_sync is_full_product_sync_running _push_order_comment cancel_magento_order _run_batch_product_sync"`
Expected: no nodes outside `docs/` and `.kilo/`. Fix any that remain.

- [ ] **Step 3: Run the whole suite**

Run: `python -m pytest connector/tests -q`
Expected: PASS, except the pre-existing failures recorded in Task 1.

- [ ] **Step 4: Byte-compile every changed Python file**

Run: `python -m compileall -q connector/sync connector/api connector/tasks.py connector/hooks.py connector/connector/doctype`
Expected: no output.

- [ ] **Step 5: Commit**

```bash
git add README.md connector graphify-out
git commit -m "docs: describe the Magento sync queue"
```

---

## Owed after the plan (owner, on a live site)

These cannot be checked from this machine:

1. `bench migrate` creates the doctype and settings fields; the Connector workspace shows the queue link.
2. With Magento reachable: saving an Item, submitting a Sales Order and a Delivery Note each reach Magento within about a minute, and the queue is empty afterwards.
3. With Magento blocked (wrong URL or firewall): changes pile up as Retrying, the settings notice appears, and the Sync Log is not flooded.
4. Restore Magento: Retrying rows drain on their own within the check interval.
5. Set the retry window to 1 hour, block Magento for over an hour: rows go On Hold, a desk notification arrives, and they are sent only after Sync now.
6. Submit a Sales Invoice for an order already completed in Magento: the comment appears and the order stays complete.
7. A full day's stock re-send (thousands of rows) drains without starving order updates.
