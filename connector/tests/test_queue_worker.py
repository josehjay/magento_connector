"""
Tests for the Magento Sync Queue worker (connector/sync/queue_worker.py).

The queue table is an in-memory fake (FakeQueue) wired behind the patched
frappe.db / frappe.get_all, so claims, conditional deletes and rows changed
mid-run behave like the real table instead of like call-recording mocks.
"""

import datetime
import unittest
from unittest.mock import MagicMock, patch

from connector.api.magento_client import MagentoAPIError

NOW = datetime.datetime(2026, 12, 1, 12, 0, 0)
QUEUE = "Magento Sync Queue"


def _row(name, task_type="Product Push", **kw):
    row = {
        "name": name,
        "task_type": task_type,
        "reference_doctype": "Item",
        "reference_name": name.upper(),
        "details": "{}",
        "attempts": 0,
        "group_key": "",
        "priority": 21,
        "queued_at": NOW - datetime.timedelta(minutes=10),
        "creation": NOW - datetime.timedelta(minutes=10),
        "claimed_at": None,
        "next_try_at": None,
        "last_tried_at": None,
        "first_failed_at": None,
        "last_error": "",
        "status": "Queued",
        "changed_while_sending": 0,
        "replace_key": "",
    }
    row.update(kw)
    return row


class FakeQueue:
    """Just enough of the Magento Sync Queue table for the worker."""

    def __init__(self):
        self.rows = {}

    # -- matching -------------------------------------------------------
    def _value(self, row, key):
        value = row.get(key)
        if key == "changed_while_sending":
            return value or 0
        return value

    def _match(self, row, filters):
        for key, cond in (filters or {}).items():
            value = self._value(row, key)
            if isinstance(cond, list):
                op, arg = cond
                if op == "in" and value not in arg:
                    return False
                if op == "not in" and value in arg:
                    return False
                if op == "<" and not (value is not None and value < arg):
                    return False
                if op == ">" and not (value is not None and value > arg):
                    return False
                if op == "!=" and value == arg:
                    return False
            elif value != cond:
                return False
        return True

    def _names(self, target):
        if isinstance(target, dict):
            return [n for n, r in self.rows.items() if self._match(r, target)]
        return [target] if target in self.rows else []

    # -- frappe.get_all / frappe.db.* ------------------------------------
    def get_all(self, doctype, filters=None, fields=None, order_by=None, limit_page_length=None, **_):
        assert doctype == QUEUE, doctype
        rows = [dict(r) for r in self.rows.values() if self._match(r, filters)]
        rows.sort(key=lambda r: (r.get("priority") or 0, r["queued_at"], r["creation"]))
        return rows[:limit_page_length] if limit_page_length else rows

    def get_value(self, doctype, name, fields=None, as_dict=False, **_):
        row = self.rows.get(name)
        if row is None:
            return None
        if isinstance(fields, (list, tuple)):
            return {f: self._value(row, f) for f in fields}
        return self._value(row, fields)

    def set_value(self, doctype, target, field, value=None, **_):
        updates = field if isinstance(field, dict) else {field: value}
        for name in self._names(target):
            self.rows[name].update(updates)

    def delete(self, doctype, filters):
        for name in self._names(filters):
            del self.rows[name]

    def exists(self, doctype, filters):
        return bool(self._names(filters))

    def sql(self, query, values=None, **_):
        if "SET claimed_at" in query:
            row = self.rows.get(values["name"])
            if (row and row["status"] in ("Queued", "Retrying")
                    and (row["claimed_at"] is None or row["claimed_at"] < values["stale"])):
                row["claimed_at"] = values["now"]
            return []
        raise AssertionError(query)


class WorkerCase(unittest.TestCase):

    def setUp(self):
        import connector.sync.queue_worker as qw
        self.qw = qw
        self._saved_handlers = dict(qw.HANDLERS)
        qw.HANDLERS.clear()

        self.frappe = self._start(patch("connector.sync.queue_worker.frappe"))
        self.sq = self._start(patch("connector.sync.queue_worker.sq"))
        self.client_cls = self._start(patch("connector.sync.queue_worker.MagentoClient"))
        self.enabled = self._start(patch("connector.sync.queue_worker._is_sync_enabled", return_value=True))
        self.log = self._start(patch("connector.sync.queue_worker.create_log"))
        self._start(patch("connector.sync.queue_worker.load_handlers"))

        self.table = FakeQueue()
        db = self.frappe.db
        self.frappe.get_all.side_effect = self.table.get_all
        db.get_value.side_effect = self.table.get_value
        db.set_value.side_effect = self.table.set_value
        db.delete.side_effect = self.table.delete
        db.exists.side_effect = self.table.exists
        db.sql.side_effect = self.table.sql

        self.frappe.utils.now_datetime.return_value = NOW
        self.sq.get_outage.return_value = None
        self.client = self.client_cls.return_value

    def tearDown(self):
        self.qw.HANDLERS.clear()
        self.qw.HANDLERS.update(self._saved_handlers)

    def _start(self, p):
        mock = p.start()
        self.addCleanup(p.stop)
        return mock

    def rows(self, *rows):
        for r in rows:
            self.table.rows[r["name"]] = dict(r)

    def row(self, name):
        return self.table.rows.get(name)

    def handler(self, task_type="Product Push", side_effect=None, on_rejected=None):
        send = MagicMock(side_effect=side_effect)
        self.qw.register_handler(task_type, send, on_rejected)
        return send


class TestOutcomes(WorkerCase):

    def test_success_deletes_row(self):
        send = self.handler()
        self.rows(_row("a"))

        result = self.qw.process_queue()

        send.assert_called_once()
        self.assertEqual(send.call_args.args[0]["name"], "a")
        self.assertIs(send.call_args.args[1], self.client)
        self.assertIsNone(self.row("a"))
        self.assertEqual(result["sent"], 1)

    def test_handler_gets_parsed_details(self):
        send = self.handler()
        self.rows(_row("a", details='{"magento_sku": "A"}'))

        self.qw.process_queue()

        self.assertEqual(send.call_args.args[0]["details"], {"magento_sku": "A"})

    def test_success_with_changed_flag_keeps_row_queued(self):
        def hook_changes_row(row, client):
            self.table.rows["a"].update(changed_while_sending=1, task_type="Product Remove")
        self.handler(side_effect=hook_changes_row)
        self.rows(_row("a"))

        self.qw.process_queue()

        kept = self.row("a")
        self.assertIsNotNone(kept)
        self.assertEqual(kept["changed_while_sending"], 0)
        self.assertIsNone(kept["claimed_at"])
        self.assertEqual(kept["task_type"], "Product Remove")

    def test_no_longer_applies_deletes_and_logs_skipped(self):
        self.handler(side_effect=self.qw.TaskNoLongerApplies("Item is gone"))
        self.rows(_row("a", task_type="Product Push"))

        result = self.qw.process_queue()

        self.assertIsNone(self.row("a"))
        self.assertEqual(result["dropped"], 1)
        kwargs = self.log.call_args.kwargs
        self.assertEqual(kwargs["operation"], "Product Push")
        self.assertEqual(kwargs["status"], "Skipped")
        self.assertEqual(kwargs["document_name"], "A")
        self.assertIn("Item is gone", kwargs["error_message"])

    def test_drop_keeps_row_when_a_newer_change_arrived_while_sending(self):
        def item_deleted_mid_send(row, client):
            self.table.rows["a"].update(changed_while_sending=1, task_type="Product Remove")
            raise self.qw.TaskNoLongerApplies("Item is gone")
        self.handler(side_effect=item_deleted_mid_send)
        self.rows(_row("a"))

        self.qw.process_queue()

        kept = self.row("a")
        self.assertEqual(kept["task_type"], "Product Remove")
        self.assertEqual(kept["changed_while_sending"], 0)
        self.log.assert_not_called()

    def test_skipped_log_uses_mapped_operation(self):
        self.handler("Order Comment", side_effect=self.qw.TaskNoLongerApplies("cancelled"))
        self.rows(_row("a", task_type="Order Comment"))

        self.qw.process_queue()

        self.assertEqual(self.log.call_args.kwargs["operation"], "Status Sync")

    def test_deferred_sets_next_try_without_attempt(self):
        self.handler(side_effect=self.qw.TaskDeferred(60))
        self.rows(_row("a"))

        self.qw.process_queue()

        r = self.row("a")
        self.assertEqual(r["next_try_at"], NOW + datetime.timedelta(seconds=60))
        self.assertIsNone(r["claimed_at"])
        self.assertEqual(r["attempts"], 0)

    def test_first_rejection_retries_in_5_minutes(self):
        self.handler(side_effect=MagentoAPIError("bad sku", 400))
        self.rows(_row("a"))

        result = self.qw.process_queue()

        r = self.row("a")
        self.assertEqual(r["attempts"], 1)
        self.assertEqual(r["status"], "Queued")
        self.assertEqual(r["next_try_at"], NOW + datetime.timedelta(minutes=5))
        self.assertEqual(r["first_failed_at"], NOW)
        self.assertEqual(r["last_tried_at"], NOW)
        self.assertIsNone(r["claimed_at"])
        self.assertIn("400", r["last_error"])
        self.assertEqual(result["rejected"], 1)
        self.frappe.db.rollback.assert_called()

    def test_second_rejection_retries_in_20_minutes(self):
        self.handler(side_effect=MagentoAPIError("bad sku", 400))
        first = NOW - datetime.timedelta(minutes=5)
        self.rows(_row("a", attempts=1, first_failed_at=first))

        self.qw.process_queue()

        r = self.row("a")
        self.assertEqual(r["attempts"], 2)
        self.assertEqual(r["next_try_at"], NOW + datetime.timedelta(minutes=20))
        self.assertEqual(r["first_failed_at"], first)

    def test_third_rejection_needs_attention(self):
        self.handler(side_effect=MagentoAPIError("bad sku", 400))
        self.rows(_row("a", attempts=2, first_failed_at=NOW))

        self.qw.process_queue()

        r = self.row("a")
        self.assertEqual(r["attempts"], 3)
        self.assertEqual(r["status"], "Needs Attention")
        self.assertIsNone(r["next_try_at"])

    def test_rejection_of_an_outdated_version_keeps_the_newer_change(self):
        on_rejected = MagicMock()

        def refused_while_user_edits(row, client):
            self.table.rows["a"].update(changed_while_sending=1)
            raise MagentoAPIError("bad", 400)
        self.handler(side_effect=refused_while_user_edits, on_rejected=on_rejected)
        self.rows(_row("a"))

        self.qw.process_queue()

        r = self.row("a")
        self.assertEqual(r["attempts"], 0)
        self.assertEqual(r["status"], "Queued")
        self.assertEqual(r["changed_while_sending"], 0)
        self.assertIsNone(r["claimed_at"])
        on_rejected.assert_not_called()

    def test_unexpected_exception_is_a_rejection(self):
        self.handler(side_effect=ValueError("boom"))
        self.rows(_row("a"))

        self.qw.process_queue()

        r = self.row("a")
        self.assertEqual(r["attempts"], 1)
        self.assertIn("boom", r["last_error"])
        self.sq.mark_down.assert_not_called()

    def test_long_error_is_truncated(self):
        self.handler(side_effect=ValueError("x" * 5000))
        self.rows(_row("a"))

        self.qw.process_queue()

        self.assertLessEqual(len(self.row("a")["last_error"]), 2000)

    def test_on_rejected_callback_called_and_cannot_break_worker(self):
        exc = MagentoAPIError("bad", 400)
        on_rejected = MagicMock(side_effect=RuntimeError("callback broke"))
        self.handler(side_effect=exc, on_rejected=on_rejected)
        second = self.handler("Stock Push")
        self.rows(_row("a"), _row("b", task_type="Stock Push"))

        self.qw.process_queue()

        on_rejected.assert_called_once()
        self.assertEqual(on_rejected.call_args.args[0]["name"], "a")
        self.assertIs(on_rejected.call_args.args[1], exc)
        second.assert_called_once()

    def test_missing_handler_is_a_rejection(self):
        self.rows(_row("a", task_type="Order Cancel"))

        self.qw.process_queue()

        r = self.row("a")
        self.assertEqual(r["attempts"], 1)
        self.assertEqual(r["last_error"], "No handler for task type Order Cancel")


class TestOutage(WorkerCase):

    def test_outage_confirmed_stops_run(self):
        first = self.handler(side_effect=MagentoAPIError("timeout"))
        second = self.handler("Stock Push")
        self.rows(_row("a"), _row("b", task_type="Stock Push"))
        self.client.ping.side_effect = MagentoAPIError("still down")

        result = self.qw.process_queue()

        first.assert_called_once()
        second.assert_not_called()
        self.sq.mark_down.assert_called_once()
        self.assertEqual(self.sq.mark_down.call_args.args[0], "unreachable")
        self.assertTrue(result["outage"])
        a = self.row("a")
        self.assertEqual(a["attempts"], 0)
        self.assertEqual(a["status"], "Retrying")
        self.assertIsNone(a["claimed_at"])
        self.assertEqual(a["last_tried_at"], NOW)

    def test_outage_marks_waiting_rows_retrying(self):
        self.handler(side_effect=MagentoAPIError("down", 503))
        self.handler("Stock Push")
        self.rows(_row("a"), _row("b", task_type="Stock Push"))
        self.client.ping.side_effect = MagentoAPIError("down", 503)

        self.qw.process_queue()

        self.assertEqual(self.row("b")["status"], "Retrying")

    def test_credentials_outage_reason(self):
        self.handler(side_effect=MagentoAPIError("no", 401))
        self.rows(_row("a"))
        self.client.ping.side_effect = MagentoAPIError("no", 401)

        self.qw.process_queue()

        self.assertEqual(self.sq.mark_down.call_args.args[0], "credentials")

    def test_per_row_403_is_a_rejection_when_magento_answers(self):
        self.handler(side_effect=MagentoAPIError("acl", 403))
        second = self.handler("Stock Push")
        self.rows(_row("a"), _row("b", task_type="Stock Push"))

        self.qw.process_queue()

        self.client.ping.assert_called_once()
        self.sq.mark_down.assert_not_called()
        self.assertEqual(self.row("a")["attempts"], 1)
        second.assert_called_once()

    def test_per_row_500_is_a_rejection_when_magento_answers(self):
        self.handler(side_effect=MagentoAPIError("bad product", 500))
        self.rows(_row("a"))

        self.qw.process_queue()

        self.sq.mark_down.assert_not_called()
        self.assertEqual(self.row("a")["attempts"], 1)

    def test_not_configured_marks_down_without_ping(self):
        self.client_cls.side_effect = MagentoAPIError("no url", not_configured=True)
        self.handler()
        self.rows(_row("a"))

        result = self.qw.process_queue()

        self.sq.mark_down.assert_called_once()
        self.assertEqual(self.sq.mark_down.call_args.args[0], "not_configured")
        self.client.ping.assert_not_called()
        self.assertTrue(result["outage"])
        self.assertEqual(self.row("a")["status"], "Retrying")

    def test_client_refused_at_token_counts_as_credentials(self):
        self.client_cls.side_effect = MagentoAPIError("bad password", 400)
        self.handler()
        self.rows(_row("a"))

        self.qw.process_queue()

        self.assertEqual(self.sq.mark_down.call_args.args[0], "credentials")

    def _down(self, due=True):
        self.sq.get_outage.return_value = {"since": NOW, "reason": "unreachable"}
        self.sq.check_due.return_value = due

    def test_down_and_check_not_due_sends_nothing(self):
        send = self.handler()
        self._down(due=False)
        self.rows(_row("a", status="Retrying"))

        self.qw.process_queue()

        self.client.ping.assert_not_called()
        send.assert_not_called()
        self.sq.apply_hold.assert_called_once()

    def test_down_and_check_fails_records_check(self):
        send = self.handler()
        self._down()
        self.rows(_row("a", status="Retrying"))
        self.client.ping.side_effect = MagentoAPIError("down")

        self.qw.process_queue()

        self.sq.record_failed_check.assert_called_once()
        self.sq.clear_down.assert_not_called()
        send.assert_not_called()

    def test_down_and_check_passes_clears_and_drains(self):
        send = self.handler()
        self._down()
        self.rows(_row("a", status="Retrying"))

        self.qw.process_queue()

        self.sq.clear_down.assert_called_once()
        send.assert_called_once()
        self.assertIsNone(self.row("a"))

    def test_down_with_only_on_hold_rows_does_not_ping(self):
        self._down()
        self.rows(_row("a", status="On Hold"))

        self.qw.process_queue()

        self.client.ping.assert_not_called()
        self.sq.apply_hold.assert_called_once()

    def test_apply_hold_called_each_run_while_down(self):
        self._down(due=False)
        self.rows(_row("a", status="Retrying"))

        self.qw.process_queue()
        self.qw.process_queue()

        self.assertEqual(self.sq.apply_hold.call_count, 2)


class TestOrderingAndSafety(WorkerCase):

    def test_rows_sent_in_priority_order(self):
        order = []
        for task_type in ("Product Push", "Stock Push", "Order Comment"):
            self.handler(task_type, side_effect=lambda row, client: order.append(row["name"]))
        self.rows(
            _row("bulk", task_type="Stock Push", priority=31),
            _row("event", task_type="Product Push", priority=21),
            _row("order", task_type="Order Comment", priority=10, group_key="77"),
        )

        self.qw.process_queue()

        self.assertEqual(order, ["order", "event", "bulk"])

    def test_later_order_row_waits_behind_on_hold_row(self):
        send = self.handler("Order Comment")
        self.rows(
            _row("early", task_type="Order Comment", group_key="77", status="On Hold",
                 creation=NOW - datetime.timedelta(hours=30)),
            _row("late", task_type="Order Comment", group_key="77"),
        )

        self.qw.process_queue()

        send.assert_not_called()
        self.assertIsNone(self.row("late")["claimed_at"])

    def test_rows_of_another_order_are_not_blocked(self):
        send = self.handler("Order Comment")
        self.rows(
            _row("other", task_type="Order Comment", group_key="78", status="On Hold",
                 creation=NOW - datetime.timedelta(hours=30)),
            _row("mine", task_type="Order Comment", group_key="77"),
        )

        self.qw.process_queue()

        send.assert_called_once()

    def test_stale_claim_is_taken_again(self):
        send = self.handler()
        self.rows(_row("a", claimed_at=NOW - datetime.timedelta(seconds=901)))

        self.qw.process_queue()

        send.assert_called_once()

    def test_fresh_claim_is_left_alone(self):
        send = self.handler()
        self.rows(_row("a", claimed_at=NOW - datetime.timedelta(seconds=30)))

        self.qw.process_queue()

        send.assert_not_called()

    def test_row_not_yet_due_is_left_alone(self):
        send = self.handler()
        self.rows(_row("a", next_try_at=NOW + datetime.timedelta(minutes=1)))

        self.qw.process_queue()

        send.assert_not_called()

    def test_worker_idle_when_sync_disabled(self):
        self.enabled.return_value = False
        self.rows(_row("a"))

        self.qw.process_queue()

        self.frappe.get_all.assert_not_called()
        self.frappe.db.set_value.assert_not_called()
        self.client_cls.assert_not_called()

    def test_switching_sync_off_mid_run_stops_and_changes_nothing(self):
        first = self.handler()
        second = self.handler("Stock Push")
        self.rows(_row("a"), _row("b", task_type="Stock Push"))
        self.enabled.side_effect = [True, True, False]

        self.qw.process_queue()

        first.assert_called_once()
        second.assert_not_called()
        b = self.row("b")
        self.assertEqual((b["status"], b["claimed_at"], b["attempts"]), ("Queued", None, 0))

    def test_time_budget_stops_between_rows(self):
        first = self.handler()
        second = self.handler("Stock Push")
        self.rows(_row("a"), _row("b", task_type="Stock Push"))
        with patch("connector.sync.queue_worker.time.monotonic", side_effect=[0, 0, 10_000, 10_000]):
            self.qw.process_queue(time_budget_seconds=100)

        first.assert_called_once()
        second.assert_not_called()

    def test_stock_successes_logged_once(self):
        self.handler("Stock Push")
        self.rows(_row("a", task_type="Stock Push"), _row("b", task_type="Stock Push"))

        self.qw.process_queue()

        self.log.assert_called_once()
        kwargs = self.log.call_args.kwargs
        self.assertEqual(kwargs["operation"], "Inventory Push")
        self.assertEqual(kwargs["status"], "Success")
        self.assertEqual(kwargs["response_payload"], {"updated": 2})


class TestStaleCopies(WorkerCase):
    """Rows change between the page fetch and their turn (review I1, I2, I3)."""

    def test_row_changed_after_page_fetch_is_sent_as_it_is_now(self):
        push = self.handler("Product Push")
        remove = self.handler("Product Remove")

        def user_deletes_b(row, client):
            self.table.rows["b"].update(task_type="Product Remove", details='{"magento_sku": "B"}')
        push.side_effect = lambda row, client: user_deletes_b(row, client) if row["name"] == "a" else None
        self.rows(_row("a"), _row("b"))

        self.qw.process_queue()

        self.assertEqual([c.args[0]["name"] for c in push.call_args_list], ["a"])
        remove.assert_called_once()
        self.assertEqual(remove.call_args.args[0]["details"], {"magento_sku": "B"})

    def test_row_discarded_after_page_fetch_is_not_sent(self):
        send = self.handler()
        send.side_effect = lambda row, client: self.table.rows.pop("b", None) if row["name"] == "a" else None
        self.rows(_row("a"), _row("b"))

        self.qw.process_queue()

        self.assertEqual([c.args[0]["name"] for c in send.call_args_list], ["a"])

    def test_row_claimed_by_another_worker_is_not_sent_twice(self):
        send = self.handler()

        def other_worker_grabs_b(row, client):
            if row["name"] == "a":
                # Another worker's claim, made a moment earlier than ours.
                self.table.rows["b"]["claimed_at"] = NOW - datetime.timedelta(seconds=1)
        send.side_effect = other_worker_grabs_b
        self.rows(_row("a"), _row("b"))

        self.qw.process_queue()

        self.assertEqual([c.args[0]["name"] for c in send.call_args_list], ["a"])
        self.assertIsNotNone(self.row("b"))

    def test_each_claim_uses_the_time_it_was_made(self):
        later = NOW + datetime.timedelta(minutes=20)
        self.frappe.utils.now_datetime.side_effect = [NOW, NOW, later, later, later, later]
        seen = {}
        send = self.handler()
        send.side_effect = lambda row, client: seen.__setitem__(row["name"], self.table.rows[row["name"]]["claimed_at"])
        self.rows(_row("a"), _row("b"))

        self.qw.process_queue()

        self.assertEqual(seen, {"a": NOW, "b": later})


class TestMinorFollowUps(WorkerCase):

    def test_older_duplicate_for_the_same_item_is_dropped_for_the_newer(self):
        """Two hooks racing can insert two rows for one key; only the newest is sent."""
        send = self.handler()
        remove = self.handler("Product Remove")
        self.rows(
            _row("old", replace_key="product:X", reference_name="X",
                 creation=NOW - datetime.timedelta(minutes=10)),
            _row("new", task_type="Product Remove", replace_key="product:X", reference_name="X",
                 creation=NOW - datetime.timedelta(minutes=9)),
        )

        self.qw.process_queue()

        send.assert_not_called()
        remove.assert_called_once()
        self.assertEqual(self.table.rows, {})
        self.log.assert_not_called()

    def test_check_answered_with_a_refusal_counts_as_magento_up(self):
        send = self.handler()
        self.sq.get_outage.return_value = {"since": NOW, "reason": "unreachable"}
        self.sq.check_due.return_value = True
        self.client.ping.side_effect = MagentoAPIError("not found", 404)
        self.rows(_row("a", status="Retrying"))

        self.qw.process_queue()

        self.sq.clear_down.assert_called_once()
        self.sq.record_failed_check.assert_not_called()
        send.assert_called_once()


class TestWiring(unittest.TestCase):

    TASK_TYPES = {
        "Product Push", "Product Disable", "Product Remove", "Stock Push",
        "Attribute Values", "Order Status", "Order Comment", "Order Cancel",
    }

    def test_all_eight_task_types_have_handlers(self):
        from connector.sync import queue_worker
        queue_worker.load_handlers()
        self.assertEqual(set(queue_worker.HANDLERS), self.TASK_TYPES)

    def test_hooks_schedule_worker_every_5_minutes(self):
        import connector.hooks as hooks
        cron = hooks.scheduler_events["cron"]
        self.assertIn("connector.tasks.process_sync_queue", cron["*/5 * * * *"])
        every_path = [p for paths in cron.values() for p in paths]
        self.assertFalse([p for p in every_path if "retry_failed_product_sync" in p])

    def test_every_scheduled_and_event_path_resolves(self):
        import importlib
        import connector.hooks as hooks

        paths = [p for paths in hooks.scheduler_events["cron"].values() for p in paths]
        for events in hooks.doc_events.values():
            for value in events.values():
                paths.extend(value if isinstance(value, list) else [value])
        for path in paths:
            module, _, attr = path.rpartition(".")
            self.assertTrue(hasattr(importlib.import_module(module), attr), path)

    @patch("connector.tasks._is_magento_enabled", return_value=True)
    @patch("connector.tasks.frappe")
    def test_process_sync_queue_skips_when_running(self, mock_frappe, _enabled):
        from connector import tasks
        with patch("connector.sync.sync_queue.is_worker_running", return_value=True):
            tasks.process_sync_queue()
        mock_frappe.enqueue.assert_not_called()

    @patch("connector.tasks._is_magento_enabled", return_value=True)
    @patch("connector.tasks.frappe")
    def test_process_sync_queue_enqueues_worker(self, mock_frappe, _enabled):
        from connector import tasks
        with patch("connector.sync.sync_queue.is_worker_running", return_value=False):
            tasks.process_sync_queue()
        args, kwargs = mock_frappe.enqueue.call_args
        self.assertEqual(args[0], "connector.sync.queue_worker.process_queue")
        self.assertEqual(kwargs["queue"], "long")
        self.assertEqual(kwargs["timeout"], 1800)
        self.assertEqual(kwargs["job_id"], "connector_sync_queue_worker")
        self.assertTrue(kwargs["deduplicate"])

    @patch("connector.tasks._is_magento_enabled", return_value=False)
    @patch("connector.tasks.frappe")
    def test_process_sync_queue_idle_when_magento_off(self, mock_frappe, _enabled):
        from connector import tasks
        tasks.process_sync_queue()
        mock_frappe.enqueue.assert_not_called()


if __name__ == "__main__":
    unittest.main()
