"""
Tests for the Magento Sync Queue: doctype definition, queue rows, outage
state and the hold rule (connector/sync/sync_queue.py).
"""

import datetime
import json
import os
import unittest
from unittest.mock import MagicMock, patch

APP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOCTYPES = os.path.join(APP, "connector", "doctype")

TASK_TYPES = [
    "Product Push", "Product Disable", "Product Remove", "Stock Push",
    "Attribute Values", "Order Status", "Order Comment", "Order Cancel",
]
STATES = ["Queued", "Retrying", "On Hold", "Needs Attention"]


def _load(*parts):
    with open(os.path.join(DOCTYPES, *parts), encoding="utf-8") as fh:
        return json.load(fh)


def _fields(doc):
    return {f["fieldname"]: f for f in doc["fields"]}


class TestDoctypeDefinition(unittest.TestCase):

    def setUp(self):
        self.queue = _load("magento_sync_queue", "magento_sync_queue.json")
        self.qf = _fields(self.queue)

    def test_task_types_and_states(self):
        self.assertEqual(self.qf["task_type"]["options"].split("\n"), TASK_TYPES)
        self.assertEqual(self.qf["status"]["options"].split("\n"), STATES)
        self.assertEqual(self.qf["status"]["default"], "Queued")

    def test_indexed_fields(self):
        for name in ("replace_key", "group_key", "status", "next_try_at", "queued_at"):
            self.assertEqual(self.qf[name].get("search_index"), 1, name)

    def test_field_order_matches_fields(self):
        self.assertEqual(self.queue["field_order"], [f["fieldname"] for f in self.queue["fields"]])
        for name in ("priority", "details", "attempts", "first_failed_at", "last_tried_at",
                     "last_error", "claimed_at", "changed_while_sending", "reference_doctype",
                     "reference_name"):
            self.assertIn(name, self.qf)

    def test_nobody_creates_rows_by_hand(self):
        self.assertEqual(self.queue["name"], "Magento Sync Queue")
        self.assertEqual(self.queue["module"], "Connector")
        for perm in self.queue["permissions"]:
            # Rows leave only through Sync now / Retry / Discard (which log),
            # never through the standard list delete or a form edit.
            for right in ("create", "write", "delete"):
                self.assertFalse(perm.get(right), (right, perm))
            self.assertEqual(perm.get("read"), 1)

    def test_settings_fields(self):
        sf = _fields(_load("magento_settings", "magento_settings.json"))
        self.assertEqual(sf["queue_retry_hours"]["default"], "24")
        self.assertEqual(sf["queue_retry_hours"]["fieldtype"], "Int")
        for name in ("magento_down_since", "magento_down_reason", "magento_last_check_at",
                     "magento_check_count", "queue_hold_notified"):
            self.assertEqual(sf[name].get("hidden"), 1, name)

    def test_product_map_retry_fields_hidden(self):
        pf = _fields(_load("magento_product_map", "magento_product_map.json"))
        self.assertEqual(pf["retry_count"].get("hidden"), 1)
        self.assertEqual(pf["last_failed_at"].get("hidden"), 1)

    def test_sync_log_knows_every_operation_the_queue_writes(self):
        from connector.sync.sync_queue import LOG_OPERATION
        ops = _fields(_load("magento_sync_log", "magento_sync_log.json"))["operation"]["options"].split("\n")
        self.assertEqual(set(LOG_OPERATION), set(TASK_TYPES))
        for task_type, op in LOG_OPERATION.items():
            self.assertIn(op, ops, task_type)


class TestSettingsValidation(unittest.TestCase):

    @patch("connector.connector.doctype.magento_settings.magento_settings.frappe")
    def test_retry_window_below_one_is_refused(self, mock_frappe):
        from connector.connector.doctype.magento_settings.magento_settings import MagentoSettings
        mock_frappe.throw.side_effect = RuntimeError
        doc = MagentoSettings.__new__(MagentoSettings)
        doc.queue_retry_hours = 0
        with self.assertRaises(RuntimeError):
            doc._validate_queue_retry_hours()
        doc.queue_retry_hours = 1
        doc._validate_queue_retry_hours()
        doc.queue_retry_hours = None
        doc._validate_queue_retry_hours()



T = datetime.datetime(2026, 12, 1, 8, 0, 0)
NOW = datetime.datetime(2026, 12, 1, 12, 0, 0)


def _frappe(mock_frappe, now=NOW, settings=None, existing=None):
    """Configure the patched frappe: clock, settings singles, and an existing row lookup."""
    settings = settings or {}
    mock_frappe.utils.now_datetime.return_value = now
    mock_frappe.db.get_single_value.side_effect = lambda _dt, field: settings.get(field)
    mock_frappe.db.get_value.return_value = existing
    return mock_frappe


class TestEnqueue(unittest.TestCase):

    @patch("connector.sync.sync_queue.frappe")
    def test_new_row_inserted_without_commit(self, mock_frappe):
        from connector.sync.sync_queue import QUEUE, enqueue_task
        _frappe(mock_frappe)
        doc = mock_frappe.new_doc.return_value
        doc.name = "row1"

        name = enqueue_task("Product Push", "Item", "ITEM-1", replace_key="product:ITEM-1",
                            details={"a": 1}, kick=False)

        self.assertEqual(name, "row1")
        mock_frappe.new_doc.assert_called_once_with(QUEUE)
        doc.insert.assert_called_once_with(ignore_permissions=True)
        mock_frappe.db.commit.assert_not_called()
        self.assertEqual(doc.task_type, "Product Push")
        self.assertEqual(doc.reference_name, "ITEM-1")
        self.assertEqual(doc.replace_key, "product:ITEM-1")
        self.assertEqual(doc.status, "Queued")
        self.assertEqual(doc.queued_at, NOW)
        self.assertEqual(json.loads(doc.details), {"a": 1})

    @patch("connector.sync.sync_queue.frappe")
    def test_event_replaces_existing_row(self, mock_frappe):
        from connector.sync.sync_queue import QUEUE, enqueue_task
        _frappe(mock_frappe, existing={"name": "row9", "claimed_at": None})

        name = enqueue_task("Product Remove", "Item", "ITEM-1", replace_key="product:ITEM-1",
                            details={"magento_sku": "ITEM-1"}, kick=False)

        self.assertEqual(name, "row9")
        mock_frappe.new_doc.assert_not_called()
        args = mock_frappe.db.set_value.call_args.args
        self.assertEqual(args[:2], (QUEUE, "row9"))
        values = args[2]
        self.assertEqual(values["task_type"], "Product Remove")
        self.assertEqual(values["status"], "Queued")
        self.assertEqual(values["attempts"], 0)
        self.assertIsNone(values["next_try_at"])
        self.assertIsNone(values["first_failed_at"])
        self.assertEqual(values["last_error"], "")
        self.assertEqual(values["queued_at"], NOW)
        self.assertEqual(json.loads(values["details"]), {"magento_sku": "ITEM-1"})
        self.assertNotIn("changed_while_sending", values)

    @patch("connector.sync.sync_queue.frappe")
    def test_scheduled_leaves_existing_row(self, mock_frappe):
        from connector.sync.sync_queue import enqueue_task
        _frappe(mock_frappe, existing={"name": "row9", "claimed_at": None})

        self.assertIsNone(enqueue_task("Stock Push", "Item", "ITEM-1", replace_key="stock:ITEM-1",
                                       scheduled=True, kick=False))
        mock_frappe.db.set_value.assert_not_called()
        mock_frappe.new_doc.assert_not_called()

    @patch("connector.sync.sync_queue.frappe")
    def test_replace_while_sending_sets_flag(self, mock_frappe):
        from connector.sync.sync_queue import enqueue_task
        _frappe(mock_frappe, existing={"name": "row9", "claimed_at": NOW - datetime.timedelta(seconds=10)})

        enqueue_task("Product Push", "Item", "ITEM-1", replace_key="product:ITEM-1", kick=False)

        self.assertEqual(mock_frappe.db.set_value.call_args.args[2]["changed_while_sending"], 1)

    @patch("connector.sync.sync_queue.frappe")
    def test_replace_with_stale_claim_does_not_set_flag(self, mock_frappe):
        from connector.sync.sync_queue import enqueue_task
        _frappe(mock_frappe, existing={"name": "row9", "claimed_at": NOW - datetime.timedelta(seconds=901)})

        enqueue_task("Product Push", "Item", "ITEM-1", replace_key="product:ITEM-1", kick=False)

        self.assertNotIn("changed_while_sending", mock_frappe.db.set_value.call_args.args[2])

    @patch("connector.sync.sync_queue.frappe")
    def test_order_task_always_inserts_with_priority_10(self, mock_frappe):
        from connector.sync.sync_queue import enqueue_task
        _frappe(mock_frappe, existing={"name": "row9", "claimed_at": None})
        doc = mock_frappe.new_doc.return_value

        enqueue_task("Order Comment", "Sales Order", "SO-1", group_key="77", kick=False)

        mock_frappe.new_doc.assert_called_once()
        mock_frappe.db.get_value.assert_not_called()
        self.assertEqual(doc.priority, 10)
        self.assertEqual(doc.group_key, "77")

    @patch("connector.sync.sync_queue.frappe")
    def test_priorities(self, mock_frappe):
        from connector.sync.sync_queue import enqueue_task
        _frappe(mock_frappe)
        cases = [
            (("Product Push", False, True), 20),
            (("Product Push", False, False), 21),
            (("Product Push", True, True), 30),
            (("Product Push", True, False), 31),
            (("Stock Push", True, False), 31),
            (("Product Remove", False, False), 21),
            (("Order Cancel", False, False), 10),
        ]
        for (task_type, scheduled, is_template), expected in cases:
            doc = MagicMock()
            mock_frappe.new_doc.return_value = doc
            key = None if task_type.startswith("Order") else f"k:{task_type}"
            enqueue_task(task_type, "Item", "X", replace_key=key, scheduled=scheduled,
                         is_template=is_template, kick=False)
            self.assertEqual(doc.priority, expected, (task_type, scheduled, is_template))

    @patch("connector.sync.sync_queue.frappe")
    def test_enqueue_kicks_worker_after_commit(self, mock_frappe):
        from connector.sync.sync_queue import WORKER_JOB_ID, enqueue_task
        _frappe(mock_frappe)

        enqueue_task("Order Comment", "Sales Order", "SO-1", group_key="77")

        kwargs = mock_frappe.enqueue.call_args.kwargs
        self.assertEqual(mock_frappe.enqueue.call_args.args[0], "connector.sync.queue_worker.process_queue")
        self.assertEqual(kwargs["job_id"], WORKER_JOB_ID)
        self.assertTrue(kwargs["deduplicate"])
        self.assertTrue(kwargs["enqueue_after_commit"])
        self.assertEqual(kwargs["queue"], "long")

    @patch("connector.sync.sync_queue.frappe")
    def test_kick_skipped_while_down(self, mock_frappe):
        from connector.sync.sync_queue import kick_worker
        _frappe(mock_frappe, settings={"magento_down_since": T})

        kick_worker()

        mock_frappe.enqueue.assert_not_called()

    @patch("connector.sync.sync_queue.frappe")
    def test_bulk_skips_existing_keys(self, mock_frappe):
        from connector.sync.sync_queue import enqueue_scheduled_bulk
        _frappe(mock_frappe)
        mock_frappe.get_all.return_value = ["stock:B"]

        added = enqueue_scheduled_bulk("Stock Push", "Item", [
            ("A", "stock:A", False), ("B", "stock:B", False), ("C", "stock:C", False),
        ])

        self.assertEqual(added, 2)
        self.assertEqual(mock_frappe.new_doc.call_count, 2)

    @patch("connector.sync.sync_queue.frappe")
    def test_drop_tasks_spares_rows_being_sent(self, mock_frappe):
        from connector.sync.sync_queue import QUEUE, drop_tasks
        _frappe(mock_frappe)
        mock_frappe.get_all.return_value = [
            {"name": "idle", "claimed_at": None},
            {"name": "stale", "claimed_at": NOW - datetime.timedelta(seconds=901)},
            {"name": "busy", "claimed_at": NOW - datetime.timedelta(seconds=5)},
        ]

        self.assertEqual(drop_tasks(["stock:A"]), 2)
        mock_frappe.db.delete.assert_called_once_with(QUEUE, {"name": ["in", ["idle", "stale"]]})


class TestMinorFollowUps(unittest.TestCase):

    @patch("connector.sync.sync_queue.frappe")
    def test_row_added_during_outage_starts_retrying(self, mock_frappe):
        from connector.sync.sync_queue import enqueue_task
        _frappe(mock_frappe, settings={"magento_down_since": T})
        doc = mock_frappe.new_doc.return_value

        enqueue_task("Order Comment", "Sales Order", "SO-1", group_key="77", kick=False)

        self.assertEqual(doc.status, "Retrying")

    @patch("connector.sync.sync_queue.frappe")
    def test_replace_during_outage_resets_to_retrying(self, mock_frappe):
        from connector.sync.sync_queue import enqueue_task
        _frappe(mock_frappe, settings={"magento_down_since": T}, existing={"name": "r", "claimed_at": None})

        enqueue_task("Product Push", "Item", "ITEM-1", replace_key="product:ITEM-1", kick=False)

        self.assertEqual(mock_frappe.db.set_value.call_args.args[2]["status"], "Retrying")

    @patch("connector.sync.sync_queue.frappe")
    def test_bulk_rows_during_outage_start_retrying(self, mock_frappe):
        from connector.sync.sync_queue import enqueue_scheduled_bulk
        _frappe(mock_frappe, settings={"magento_down_since": T})
        mock_frappe.get_all.return_value = []
        doc = mock_frappe.new_doc.return_value

        enqueue_scheduled_bulk("Stock Push", "Item", [("A", "stock:A", False)])

        self.assertEqual(doc.status, "Retrying")

    @patch("connector.sync.sync_queue.is_worker_running", return_value=True)
    @patch("connector.sync.sync_queue.frappe")
    def test_kick_skipped_when_worker_already_running(self, mock_frappe, _running):
        from connector.sync.sync_queue import kick_worker
        _frappe(mock_frappe)
        kick_worker()
        mock_frappe.enqueue.assert_not_called()

    def test_long_keys_fit_the_column_and_stay_distinct(self):
        from connector.sync.sync_queue import queue_key
        short = "product:ITEM-1"
        self.assertEqual(queue_key(short), short)
        a = queue_key("product:" + "X" * 200)
        b = queue_key("product:" + "X" * 199 + "Y")
        self.assertLessEqual(len(a), 140)
        self.assertNotEqual(a, b)
        self.assertEqual(a, queue_key("product:" + "X" * 200))
        self.assertIsNone(queue_key(None))

    @patch("connector.sync.sync_queue.frappe")
    def test_enqueue_and_drop_use_the_shortened_key(self, mock_frappe):
        from connector.sync.sync_queue import drop_tasks, enqueue_task, queue_key
        _frappe(mock_frappe)
        long_key = "product:" + "X" * 200
        doc = mock_frappe.new_doc.return_value

        enqueue_task("Product Push", "Item", "X", replace_key=long_key, kick=False)
        self.assertEqual(doc.replace_key, queue_key(long_key))

        mock_frappe.get_all.return_value = []
        drop_tasks([long_key])
        self.assertEqual(mock_frappe.get_all.call_args.kwargs["filters"]["replace_key"], ["in", [queue_key(long_key)]])


class TestOutageState(unittest.TestCase):

    def _writes(self, mock_frappe):
        return {c.args[1]: c.args[2] for c in mock_frappe.db.set_single_value.call_args_list}

    @patch("connector.sync.sync_queue.frappe")
    def test_mark_down_starts_outage(self, mock_frappe):
        from connector.sync.sync_queue import mark_down
        _frappe(mock_frappe)

        mark_down("unreachable", now=T)

        writes = self._writes(mock_frappe)
        self.assertEqual(writes["magento_down_since"], T)
        self.assertEqual(writes["magento_down_reason"], "unreachable")
        self.assertEqual(writes["magento_check_count"], 0)
        self.assertEqual(writes["queue_hold_notified"], 0)

    @patch("connector.sync.sync_queue.frappe")
    def test_mark_down_keeps_first_since(self, mock_frappe):
        from connector.sync.sync_queue import mark_down
        _frappe(mock_frappe, settings={"magento_down_since": T, "magento_down_reason": "unreachable"})

        mark_down("credentials", now=NOW)

        writes = self._writes(mock_frappe)
        self.assertNotIn("magento_down_since", writes)
        self.assertEqual(writes["magento_down_reason"], "credentials")

    @patch("connector.sync.sync_queue.frappe")
    def test_record_failed_check_and_clear(self, mock_frappe):
        from connector.sync.sync_queue import clear_down, record_failed_check
        _frappe(mock_frappe, settings={"magento_down_since": T, "magento_check_count": 2})

        record_failed_check(now=NOW)
        writes = self._writes(mock_frappe)
        self.assertEqual(writes["magento_last_check_at"], NOW)
        self.assertEqual(writes["magento_check_count"], 3)

        mock_frappe.db.set_single_value.reset_mock()
        clear_down()
        writes = self._writes(mock_frappe)
        self.assertEqual(set(writes), {"magento_down_since", "magento_down_reason", "magento_last_check_at",
                                       "magento_check_count", "queue_hold_notified"})
        self.assertIsNone(writes["magento_down_since"])

    @patch("connector.sync.sync_queue.frappe")
    def test_get_outage(self, mock_frappe):
        from connector.sync.sync_queue import get_outage
        _frappe(mock_frappe)
        self.assertIsNone(get_outage())
        _frappe(mock_frappe, settings={"magento_down_since": "2026-12-01 08:00:00", "magento_down_reason": "unreachable",
                                       "magento_check_count": 2, "magento_last_check_at": "2026-12-01 08:15:00"})
        outage = get_outage()
        self.assertEqual(outage["since"], T)
        self.assertEqual(outage["last_check_at"], T + datetime.timedelta(minutes=15))
        self.assertEqual(outage["check_count"], 2)
        self.assertEqual(outage["reason"], "unreachable")

    def test_check_due_schedule(self):
        from connector.sync.sync_queue import check_due
        m = lambda n: datetime.timedelta(minutes=n)  # noqa: E731

        def outage(count, last):
            return {"since": T, "reason": "unreachable", "check_count": count, "last_check_at": last}

        self.assertFalse(check_due(outage(0, None), T + m(4)))
        self.assertTrue(check_due(outage(0, None), T + m(5)))
        self.assertFalse(check_due(outage(1, T + m(5)), T + m(14)))
        self.assertTrue(check_due(outage(1, T + m(5)), T + m(15)))
        self.assertTrue(check_due(outage(2, T + m(15)), T + m(35)))
        self.assertFalse(check_due(outage(3, T + m(35)), T + m(74)))
        self.assertTrue(check_due(outage(3, T + m(35)), T + m(75)))
        self.assertTrue(check_due(outage(4, T + m(75)), T + m(135)))
        self.assertFalse(check_due(outage(9, T + m(300)), T + m(359)))
        self.assertTrue(check_due(outage(9, T + m(300)), T + m(360)))


class TestEmptyDatetimeSentinel(unittest.TestCase):
    """Frappe reads an empty Datetime on a Single as datetime(1, 1, 1), not None."""

    SENTINEL = datetime.datetime(1, 1, 1, 0, 0)

    @patch("connector.sync.sync_queue.frappe")
    def test_empty_down_since_is_no_outage(self, mock_frappe):
        from connector.sync.sync_queue import get_outage
        _frappe(mock_frappe, settings={"magento_down_since": self.SENTINEL,
                                       "magento_last_check_at": self.SENTINEL})
        self.assertIsNone(get_outage())

    @patch("connector.sync.sync_queue.frappe")
    def test_kick_runs_when_down_since_is_sentinel(self, mock_frappe):
        from connector.sync.sync_queue import kick_worker
        _frappe(mock_frappe, settings={"magento_down_since": self.SENTINEL})
        kick_worker()
        mock_frappe.enqueue.assert_called_once()

    @patch("connector.sync.sync_queue.frappe")
    def test_mark_down_records_real_start_over_sentinel(self, mock_frappe):
        from connector.sync.sync_queue import mark_down
        _frappe(mock_frappe, settings={"magento_down_since": self.SENTINEL})
        mark_down("unreachable", now=T)
        writes = {c.args[1]: c.args[2] for c in mock_frappe.db.set_single_value.call_args_list}
        self.assertEqual(writes["magento_down_since"], T)

    @patch("connector.sync.sync_queue.frappe")
    def test_sentinel_last_check_falls_back_to_since(self, mock_frappe):
        from connector.sync.sync_queue import get_outage
        _frappe(mock_frappe, settings={"magento_down_since": T, "magento_last_check_at": self.SENTINEL})
        self.assertIsNone(get_outage()["last_check_at"])

    @patch("connector.sync.sync_queue.frappe")
    def test_state_writes_do_not_touch_settings_modified(self, mock_frappe):
        from connector.sync.sync_queue import clear_down, mark_down, record_failed_check
        _frappe(mock_frappe)
        mark_down("unreachable", now=T)
        record_failed_check(now=T)
        clear_down()
        calls = mock_frappe.db.set_single_value.call_args_list
        self.assertTrue(calls)
        for c in calls:
            self.assertIs(c.kwargs.get("update_modified"), False, c)


class TestHoldRule(unittest.TestCase):

    ROWS = [
        {"name": "early", "queued_at": T - datetime.timedelta(hours=1)},
        {"name": "late", "queued_at": T + datetime.timedelta(hours=2)},
    ]

    def _held(self, mock_frappe):
        return [c.args[1] for c in mock_frappe.db.set_value.call_args_list
                if c.args[2] == {"status": "On Hold"} or c.args[2:4] == ("status", "On Hold")]

    def _outage(self):
        return {"since": T, "reason": "unreachable", "check_count": 0, "last_check_at": None}

    @patch("connector.sync.sync_queue.notify_admins")
    @patch("connector.sync.sync_queue.frappe")
    def test_rows_past_window_go_on_hold(self, mock_frappe, _notify):
        from connector.sync.sync_queue import apply_hold
        mock_frappe.get_all.return_value = self.ROWS

        _frappe(mock_frappe, now=T, settings={"queue_retry_hours": 24})
        self.assertEqual(apply_hold(self._outage(), T + datetime.timedelta(hours=25)), 1)
        self.assertEqual(self._held(mock_frappe), ["early"])

        mock_frappe.db.set_value.reset_mock()
        self.assertEqual(apply_hold(self._outage(), T + datetime.timedelta(hours=27)), 2)
        self.assertEqual(self._held(mock_frappe), ["early", "late"])

    @patch("connector.sync.sync_queue.notify_admins")
    @patch("connector.sync.sync_queue.frappe")
    def test_window_setting_is_honoured(self, mock_frappe, _notify):
        from connector.sync.sync_queue import apply_hold
        mock_frappe.get_all.return_value = [{"name": "r", "queued_at": T}]
        _frappe(mock_frappe, settings={"queue_retry_hours": 2})

        self.assertEqual(apply_hold(self._outage(), T + datetime.timedelta(hours=1, minutes=59)), 0)
        self.assertEqual(apply_hold(self._outage(), T + datetime.timedelta(hours=2, minutes=1)), 1)

    @patch("connector.sync.sync_queue.frappe")
    def test_window_floor(self, mock_frappe):
        from connector.sync.sync_queue import retry_window_hours
        for value, expected in ((None, 24), (0, 24), (-3, 24), ("", 24), (6, 6), ("12", 12)):
            _frappe(mock_frappe, settings={"queue_retry_hours": value})
            self.assertEqual(retry_window_hours(), expected, value)

    @patch("connector.sync.sync_queue.notify_admins")
    @patch("connector.sync.sync_queue.frappe")
    def test_notifies_once_per_outage(self, mock_frappe, mock_notify):
        from connector.sync.sync_queue import apply_hold
        state = {"queue_retry_hours": 24, "queue_hold_notified": 0}
        _frappe(mock_frappe, settings=state)
        mock_frappe.db.set_single_value.side_effect = lambda _dt, f, v, **_k: state.__setitem__(f, v)
        mock_frappe.get_all.return_value = self.ROWS
        mock_frappe.db.count.return_value = 5

        apply_hold(self._outage(), T + datetime.timedelta(hours=25))
        apply_hold(self._outage(), T + datetime.timedelta(hours=27))

        mock_notify.assert_called_once()
        subject, message = mock_notify.call_args.args
        self.assertEqual(subject, "Magento changes are on hold")
        self.assertEqual(
            message,
            "Magento has been unreachable for 24 hours. 5 changes are waiting. "
            "Open the Magento Sync Queue and press Sync now once Magento is back.",
        )

    @patch("connector.sync.sync_queue.notify_admins")
    @patch("connector.sync.sync_queue.frappe")
    def test_no_notice_when_nothing_moves(self, mock_frappe, mock_notify):
        from connector.sync.sync_queue import apply_hold
        _frappe(mock_frappe, settings={"queue_retry_hours": 24})
        mock_frappe.get_all.return_value = self.ROWS

        self.assertEqual(apply_hold(self._outage(), T + datetime.timedelta(hours=1)), 0)
        mock_notify.assert_not_called()

    @patch("connector.sync.sync_queue.frappe")
    def test_notify_admins_never_raises(self, mock_frappe):
        from connector.sync.sync_queue import notify_admins
        mock_frappe.get_all.side_effect = RuntimeError("db gone")
        notify_admins("s", "m")



class TestDeskFiles(unittest.TestCase):

    def _read(self, *parts):
        with open(os.path.join(APP, *parts), encoding="utf-8") as fh:
            return fh.read()

    def test_workspace_links_to_queue(self):
        ws = json.loads(self._read("connector", "workspace", "connector", "connector.json"))
        self.assertTrue(any(l.get("link_to") == "Magento Sync Queue" for l in ws["links"]))
        self.assertTrue(any(s.get("link_to") == "Magento Sync Queue" for s in ws["shortcuts"]))
        blocks = json.loads(ws["content"])
        self.assertTrue(any((b.get("data") or {}).get("shortcut_name") == "Magento Sync Queue" for b in blocks))

    def test_list_js_calls_the_three_actions(self):
        js = self._read("connector", "doctype", "magento_sync_queue", "magento_sync_queue_list.js")
        for method in ("sync_now", "retry_rows", "discard_rows"):
            self.assertIn(f"connector.sync.queue_actions.{method}", js)
        self.assertIn("Order updates are discarded for good.", js)

    def test_form_js_offers_retry_and_discard(self):
        js = self._read("connector", "doctype", "magento_sync_queue", "magento_sync_queue.js")
        self.assertIn("connector.sync.queue_actions.retry_rows", js)
        self.assertIn("connector.sync.queue_actions.discard_rows", js)

    def test_settings_js_reads_summary_and_offers_sync_now(self):
        js = self._read("public", "js", "magento_settings.js")
        self.assertIn("connector.sync.queue_actions.get_queue_summary", js)
        self.assertIn("connector.sync.queue_actions.sync_now", js)
        self.assertIn("/app/magento-sync-queue", js)

    def test_settings_js_offers_resync_with_preview(self):
        js = self._read("public", "js", "magento_settings.js")
        self.assertIn("Resync failed order updates", js)
        self.assertIn("connector.sync.queue_actions.resync_order_updates", js)
        self.assertIn("dry_run: 1", js)
        self.assertIn("dry_run: 0", js)


if __name__ == "__main__":
    unittest.main()
