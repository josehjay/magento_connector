"""
Tests for the Magento Sync Queue worker (connector/sync/queue_worker.py).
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
        "status": "Queued",
    }
    row.update(kw)
    return row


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

        self.frappe.utils.now_datetime.return_value = NOW
        self.frappe.db.exists.return_value = False
        self.frappe.db.get_value.return_value = 0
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
        self.frappe.get_all.side_effect = [list(rows), []]

    def handler(self, task_type="Product Push", side_effect=None, on_rejected=None):
        send = MagicMock(side_effect=side_effect)
        self.qw.register_handler(task_type, send, on_rejected)
        return send

    def updates(self, name):
        merged = {}
        for c in self.frappe.db.set_value.call_args_list:
            if c.args[0] == QUEUE and c.args[1] == name:
                if isinstance(c.args[2], dict):
                    merged.update(c.args[2])
                else:
                    merged[c.args[2]] = c.args[3]
        return merged

    def deleted(self):
        return [c.args[1]["name"] for c in self.frappe.db.delete.call_args_list if c.args[0] == QUEUE]


class TestOutcomes(WorkerCase):

    def test_success_deletes_row(self):
        send = self.handler()
        self.rows(_row("a"))

        result = self.qw.process_queue()

        send.assert_called_once()
        self.assertEqual(send.call_args.args[0]["name"], "a")
        self.assertIs(send.call_args.args[1], self.client)
        self.assertEqual(self.deleted(), ["a"])
        self.assertEqual(result["sent"], 1)
        self.assertEqual(self.updates("a")["claimed_at"], NOW)

    def test_handler_gets_parsed_details(self):
        send = self.handler()
        self.rows(_row("a", details='{"magento_sku": "A"}'))

        self.qw.process_queue()

        self.assertEqual(send.call_args.args[0]["details"], {"magento_sku": "A"})

    def test_success_with_changed_flag_keeps_row_queued(self):
        self.handler()
        self.frappe.db.get_value.return_value = 1
        self.rows(_row("a"))

        self.qw.process_queue()

        self.assertEqual(self.deleted(), [])
        u = self.updates("a")
        self.assertEqual(u["changed_while_sending"], 0)
        self.assertIsNone(u["claimed_at"])

    def test_no_longer_applies_deletes_and_logs_skipped(self):
        self.handler(side_effect=self.qw.TaskNoLongerApplies("Item is gone"))
        self.rows(_row("a", task_type="Product Push"))

        result = self.qw.process_queue()

        self.assertEqual(self.deleted(), ["a"])
        self.assertEqual(result["dropped"], 1)
        kwargs = self.log.call_args.kwargs
        self.assertEqual(kwargs["operation"], "Product Push")
        self.assertEqual(kwargs["status"], "Skipped")
        self.assertEqual(kwargs["document_name"], "A")
        self.assertIn("Item is gone", kwargs["error_message"])

    def test_skipped_log_uses_mapped_operation(self):
        self.handler("Order Comment", side_effect=self.qw.TaskNoLongerApplies("cancelled"))
        self.rows(_row("a", task_type="Order Comment"))

        self.qw.process_queue()

        self.assertEqual(self.log.call_args.kwargs["operation"], "Status Sync")

    def test_deferred_sets_next_try_without_attempt(self):
        self.handler(side_effect=self.qw.TaskDeferred(60))
        self.rows(_row("a"))

        self.qw.process_queue()

        u = self.updates("a")
        self.assertEqual(u["next_try_at"], NOW + datetime.timedelta(seconds=60))
        self.assertIsNone(u["claimed_at"])
        self.assertNotIn("attempts", u)
        self.assertEqual(self.deleted(), [])

    def test_first_rejection_retries_in_5_minutes(self):
        self.handler(side_effect=MagentoAPIError("bad sku", 400))
        self.rows(_row("a"))

        result = self.qw.process_queue()

        u = self.updates("a")
        self.assertEqual(u["attempts"], 1)
        self.assertEqual(u["status"], "Queued")
        self.assertEqual(u["next_try_at"], NOW + datetime.timedelta(minutes=5))
        self.assertEqual(u["first_failed_at"], NOW)
        self.assertEqual(u["last_tried_at"], NOW)
        self.assertIsNone(u["claimed_at"])
        self.assertIn("400", u["last_error"])
        self.assertEqual(result["rejected"], 1)
        self.frappe.db.rollback.assert_called()

    def test_second_rejection_retries_in_20_minutes(self):
        self.handler(side_effect=MagentoAPIError("bad sku", 400))
        first = NOW - datetime.timedelta(minutes=5)
        self.rows(_row("a", attempts=1, first_failed_at=first))

        self.qw.process_queue()

        u = self.updates("a")
        self.assertEqual(u["attempts"], 2)
        self.assertEqual(u["next_try_at"], NOW + datetime.timedelta(minutes=20))
        self.assertNotIn("first_failed_at", u)

    def test_third_rejection_needs_attention(self):
        self.handler(side_effect=MagentoAPIError("bad sku", 400))
        self.rows(_row("a", attempts=2, first_failed_at=NOW))

        self.qw.process_queue()

        u = self.updates("a")
        self.assertEqual(u["attempts"], 3)
        self.assertEqual(u["status"], "Needs Attention")
        self.assertIsNone(u["next_try_at"])

    def test_unexpected_exception_is_a_rejection(self):
        self.handler(side_effect=ValueError("boom"))
        self.rows(_row("a"))

        self.qw.process_queue()

        u = self.updates("a")
        self.assertEqual(u["attempts"], 1)
        self.assertIn("boom", u["last_error"])
        self.sq.mark_down.assert_not_called()

    def test_long_error_is_truncated(self):
        self.handler(side_effect=ValueError("x" * 5000))
        self.rows(_row("a"))

        self.qw.process_queue()

        self.assertLessEqual(len(self.updates("a")["last_error"]), 2000)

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

        u = self.updates("a")
        self.assertEqual(u["attempts"], 1)
        self.assertEqual(u["last_error"], "No handler for task type Order Cancel")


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
        u = self.updates("a")
        self.assertNotIn("attempts", u)
        self.assertEqual(u["status"], "Retrying")
        self.assertIsNone(u["claimed_at"])

    def test_outage_marks_waiting_rows_retrying(self):
        self.handler(side_effect=MagentoAPIError("down", 503))
        self.rows(_row("a"))
        self.client.ping.side_effect = MagentoAPIError("down", 503)

        self.qw.process_queue()

        bulk = [c for c in self.frappe.db.set_value.call_args_list if c.args[1] == {"status": "Queued"}]
        self.assertEqual(len(bulk), 1)
        self.assertEqual(bulk[0].args[2:4], ("status", "Retrying"))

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
        self.assertEqual(self.updates("a")["attempts"], 1)
        second.assert_called_once()

    def test_per_row_500_is_a_rejection_when_magento_answers(self):
        self.handler(side_effect=MagentoAPIError("bad product", 500))
        self.rows(_row("a"))

        self.qw.process_queue()

        self.sq.mark_down.assert_not_called()
        self.assertEqual(self.updates("a")["attempts"], 1)

    def test_not_configured_marks_down_without_ping(self):
        self.client_cls.side_effect = MagentoAPIError("no url", not_configured=True)
        self.rows(_row("a"))

        result = self.qw.process_queue()

        self.sq.mark_down.assert_called_once()
        self.assertEqual(self.sq.mark_down.call_args.args[0], "not_configured")
        self.client.ping.assert_not_called()
        self.assertTrue(result["outage"])

    def test_client_refused_at_token_counts_as_credentials(self):
        self.client_cls.side_effect = MagentoAPIError("bad password", 400)
        self.rows(_row("a"))

        self.qw.process_queue()

        self.assertEqual(self.sq.mark_down.call_args.args[0], "credentials")

    def test_down_and_check_not_due_sends_nothing(self):
        send = self.handler()
        self.sq.get_outage.return_value = {"since": NOW, "reason": "unreachable"}
        self.frappe.db.exists.return_value = True
        self.sq.check_due.return_value = False

        self.qw.process_queue()

        self.client.ping.assert_not_called()
        send.assert_not_called()
        self.sq.apply_hold.assert_called_once()

    def test_down_and_check_fails_records_check(self):
        send = self.handler()
        self.sq.get_outage.return_value = {"since": NOW, "reason": "unreachable"}
        self.frappe.db.exists.return_value = True
        self.sq.check_due.return_value = True
        self.client.ping.side_effect = MagentoAPIError("down")

        self.qw.process_queue()

        self.sq.record_failed_check.assert_called_once()
        self.sq.clear_down.assert_not_called()
        send.assert_not_called()

    def test_down_and_check_passes_clears_and_drains(self):
        send = self.handler()
        self.sq.get_outage.return_value = {"since": NOW, "reason": "unreachable"}
        self.frappe.db.exists.side_effect = [True]
        self.sq.check_due.return_value = True
        self.rows(_row("a"))

        self.qw.process_queue()

        self.sq.clear_down.assert_called_once()
        send.assert_called_once()

    def test_down_with_only_on_hold_rows_does_not_ping(self):
        self.sq.get_outage.return_value = {"since": NOW, "reason": "unreachable"}
        self.frappe.db.exists.return_value = False
        self.sq.check_due.return_value = True

        self.qw.process_queue()

        self.client.ping.assert_not_called()
        self.sq.apply_hold.assert_called_once()

    def test_apply_hold_called_each_run_while_down(self):
        self.sq.get_outage.return_value = {"since": NOW, "reason": "unreachable"}
        self.sq.check_due.return_value = False
        self.frappe.db.exists.return_value = True

        self.qw.process_queue()
        self.qw.process_queue()

        self.assertEqual(self.sq.apply_hold.call_count, 2)


class TestOrderingAndSafety(WorkerCase):

    def test_rows_fetched_in_priority_order(self):
        self.handler()
        self.rows(_row("a"))

        self.qw.process_queue()

        kwargs = self.frappe.get_all.call_args_list[0].kwargs
        self.assertEqual(kwargs["order_by"], "priority asc, queued_at asc, creation asc")
        self.assertEqual(kwargs["filters"]["status"], ["in", ["Queued", "Retrying"]])

    def test_later_order_row_waits_behind_on_hold_row(self):
        send = self.handler("Order Comment")
        self.frappe.db.exists.return_value = True  # an older row for the same order exists
        row = _row("late", task_type="Order Comment", group_key="77")
        self.rows(row)

        self.qw.process_queue()

        send.assert_not_called()
        self.assertEqual(self.updates("late"), {})
        filters = self.frappe.db.exists.call_args.args[1]
        self.assertEqual(filters["group_key"], "77")
        self.assertEqual(filters["creation"], ["<", row["creation"]])

    def test_rows_without_group_are_not_checked_for_order(self):
        self.handler()
        self.rows(_row("a"))

        self.qw.process_queue()

        self.frappe.db.exists.assert_not_called()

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

        self.qw.process_queue()

        self.frappe.get_all.assert_not_called()
        self.frappe.db.set_value.assert_not_called()
        self.client_cls.assert_not_called()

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
