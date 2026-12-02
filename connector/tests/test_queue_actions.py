"""
Sync now / Retry / Discard / summary for the Magento Sync Queue
(connector/sync/queue_actions.py).
"""

import datetime
import json
import unittest
from unittest.mock import MagicMock, patch

from connector.api.magento_client import MagentoAPIError

NOW = datetime.datetime(2026, 12, 1, 12, 0, 0)
QUEUE = "Magento Sync Queue"


class ActionsCase(unittest.TestCase):

    def setUp(self):
        import connector.sync.queue_actions as qa
        self.qa = qa
        self.frappe = self._start(patch("connector.sync.queue_actions.frappe"))
        self.sq = self._start(patch("connector.sync.queue_actions.sq"))
        self.client_cls = self._start(patch("connector.sync.queue_actions.MagentoClient"))
        self.guard = self._start(patch("connector.sync.queue_actions.require_admin"))
        self.log = self._start(patch("connector.sync.queue_actions.create_log"))
        self.frappe.utils.now_datetime.return_value = NOW
        self.frappe.session.user = "admin@example.com"

    def _start(self, p):
        mock = p.start()
        self.addCleanup(p.stop)
        return mock

    def resets(self):
        return [c.args[1] for c in self.frappe.db.set_value.call_args_list
                if c.args[0] == QUEUE and isinstance(c.args[2], dict) and c.args[2].get("status") == "Queued"]


class TestSyncNow(ActionsCase):

    def test_sync_now_resets_three_states_and_starts_worker(self):
        self.frappe.get_all.return_value = [
            {"name": "a", "claimed_at": None},
            {"name": "b", "claimed_at": None},
        ]

        result = self.qa.sync_now()

        self.assertEqual(result, {"ok": True, "reset": 2})
        filters = self.frappe.get_all.call_args.kwargs["filters"]
        self.assertEqual(filters["status"], ["in", ["Retrying", "On Hold", "Needs Attention"]])
        self.assertEqual(self.resets(), ["a", "b"])
        values = self.frappe.db.set_value.call_args_list[0].args[2]
        self.assertEqual(values, {"status": "Queued", "attempts": 0, "next_try_at": None, "queued_at": NOW})
        self.sq.clear_down.assert_called_once()
        self.frappe.db.commit.assert_called()
        self.assertEqual(self.frappe.enqueue.call_count, 1)
        kwargs = self.frappe.enqueue.call_args.kwargs
        self.assertEqual(kwargs["job_id"], "connector_sync_queue_worker")
        self.assertTrue(kwargs["deduplicate"])

    def test_sync_now_while_down_changes_nothing(self):
        self.client_cls.return_value.ping.side_effect = MagentoAPIError("timeout")

        result = self.qa.sync_now()

        self.assertEqual(result, {"ok": False, "message": "Magento is still unreachable.", "reason": "unreachable"})
        self.frappe.db.set_value.assert_not_called()
        self.sq.clear_down.assert_not_called()
        self.frappe.enqueue.assert_not_called()

    def test_sync_now_messages_by_reason(self):
        cases = [
            (MagentoAPIError("no url", not_configured=True), "Magento connection is not configured."),
            (MagentoAPIError("denied", 401), "Magento refused the connector's credentials."),
            (MagentoAPIError("down", 503), "Magento is still unreachable."),
        ]
        for exc, message in cases:
            self.client_cls.reset_mock()
            self.client_cls.side_effect = exc if exc.not_configured else None
            self.client_cls.return_value.ping.side_effect = None if exc.not_configured else exc
            self.assertEqual(self.qa.sync_now()["message"], message)

    def test_sync_now_twice_is_harmless(self):
        self.frappe.get_all.side_effect = [[{"name": "a", "claimed_at": None}], []]

        first = self.qa.sync_now()
        second = self.qa.sync_now()

        self.assertEqual(first, {"ok": True, "reset": 1})
        self.assertEqual(second, {"ok": True, "reset": 0})
        self.assertEqual(self.frappe.enqueue.call_count, 2)
        for c in self.frappe.enqueue.call_args_list:
            self.assertTrue(c.kwargs["deduplicate"])

    def test_sync_now_skips_rows_being_sent(self):
        self.frappe.get_all.return_value = [
            {"name": "busy", "claimed_at": NOW - datetime.timedelta(seconds=30)},
            {"name": "idle", "claimed_at": None},
        ]
        self.assertEqual(self.qa.sync_now()["reset"], 1)
        self.assertEqual(self.resets(), ["idle"])


class TestRowActions(ActionsCase):

    def test_retry_rows_skips_rows_being_sent(self):
        self.frappe.get_all.return_value = [
            {"name": "busy", "claimed_at": NOW - datetime.timedelta(seconds=30)},
            {"name": "idle", "claimed_at": None},
        ]

        result = self.qa.retry_rows(["busy", "idle"])

        self.assertEqual(result, {"reset": 1})
        self.assertEqual(self.resets(), ["idle"])
        self.assertEqual(self.frappe.get_all.call_args.kwargs["filters"], {"name": ["in", ["busy", "idle"]]})
        self.frappe.enqueue.assert_called_once()

    def test_discard_writes_skipped_log_and_counts_order_rows(self):
        self.frappe.get_all.return_value = [
            {"name": "a", "claimed_at": None, "task_type": "Order Comment",
             "reference_doctype": "Sales Order", "reference_name": "SO-1"},
            {"name": "b", "claimed_at": None, "task_type": "Stock Push",
             "reference_doctype": "Item", "reference_name": "ITEM-1"},
        ]

        result = self.qa.discard_rows(["a", "b"])

        self.assertEqual(result, {"discarded": 2, "permanent": 1})
        self.frappe.db.delete.assert_called_once_with(QUEUE, {"name": ["in", ["a", "b"]]})
        self.assertEqual(self.log.call_count, 2)
        first = self.log.call_args_list[0].kwargs
        self.assertEqual((first["operation"], first["status"], first["document_name"]),
                         ("Status Sync", "Skipped", "SO-1"))
        self.assertEqual(first["error_message"], "Discarded by admin@example.com")
        self.assertEqual(self.log.call_args_list[1].kwargs["operation"], "Inventory Push")

    def test_discard_skips_rows_being_sent(self):
        self.frappe.get_all.return_value = [
            {"name": "busy", "claimed_at": NOW, "task_type": "Stock Push",
             "reference_doctype": "Item", "reference_name": "X"},
        ]
        self.assertEqual(self.qa.discard_rows(["busy"]), {"discarded": 0, "permanent": 0})
        self.frappe.db.delete.assert_not_called()

    def test_discard_accepts_json_string(self):
        self.frappe.get_all.return_value = []
        self.qa.discard_rows(json.dumps(["a", "b"]))
        self.assertEqual(self.frappe.get_all.call_args.kwargs["filters"], {"name": ["in", ["a", "b"]]})

    def test_empty_selection_does_nothing(self):
        self.assertEqual(self.qa.retry_rows("[]"), {"reset": 0})
        self.assertEqual(self.qa.discard_rows([]), {"discarded": 0, "permanent": 0})
        self.frappe.get_all.assert_not_called()


class TestSummary(ActionsCase):

    def test_summary_counts(self):
        counts = {"Queued": 3, "Retrying": 4, "On Hold": 2, "Needs Attention": 1}
        self.frappe.db.count.side_effect = lambda dt, filters: counts[filters["status"]]
        self.sq.get_outage.return_value = {"since": NOW, "reason": "unreachable"}
        self.sq.retry_window_hours.return_value = 24

        self.assertEqual(self.qa.get_queue_summary(), {
            "waiting": 7,
            "on_hold": 2,
            "needs_attention": 1,
            "down_since": str(NOW),
            "down_reason": "unreachable",
            "retry_hours": 24,
        })

    def test_summary_when_up(self):
        self.frappe.db.count.return_value = 0
        self.sq.get_outage.return_value = None
        self.sq.retry_window_hours.return_value = 6
        summary = self.qa.get_queue_summary()
        self.assertIsNone(summary["down_since"])
        self.assertEqual(summary["down_reason"], "")


def _log(name, operation, document_name, doctype_name="Item", status="Failed", magento_id=""):
    return {"name": name, "operation": operation, "status": status, "doctype_name": doctype_name,
            "document_name": document_name, "magento_id": magento_id}


class TestResyncFromLogs(ActionsCase):

    def setUp(self):
        super().setUp()
        self.enqueue_product = self._start(patch("connector.sync.product_sync._enqueue_product_sync"))
        self.queue_orders = self._start(patch("connector.sync.status_sync.queue_order_updates_for_sales_order",
                                              return_value=2))
        self.frappe.db.exists.return_value = True

    def _run(self, *logs):
        self.frappe.get_all.return_value = [dict(l) for l in logs]
        return self.qa.resync_from_logs([l["name"] for l in logs])

    def test_each_operation_becomes_the_right_queue_row(self):
        result = self._run(
            _log("L1", "Product Push", "ITEM-1"),
            _log("L2", "Disable in Magento", "ITEM-2"),
            _log("L3", "Remove from Magento", "ITEM-3", magento_id="55"),
            _log("L4", "Inventory Push", "ITEM-4", magento_id="SKU-4"),
            _log("L5", "Attribute Map", "Size", doctype_name="Item Attribute", magento_id="size"),
            _log("L6", "Status Sync", "SO-1", doctype_name="Sales Order", magento_id="77"),
        )

        self.assertEqual([(c.args, c.kwargs) for c in self.enqueue_product.call_args_list], [
            (("ITEM-1",), {"mode": "push"}),
            (("ITEM-2",), {"mode": "disable"}),
            (("ITEM-3",), {"mode": "remove", "details": {"magento_product_id": 55, "magento_sku": "ITEM-3"}}),
        ])
        enqueued = [(c.args, c.kwargs.get("replace_key")) for c in self.sq.enqueue_task.call_args_list]
        self.assertEqual(enqueued, [
            (("Stock Push", "Item", "ITEM-4"), "stock:ITEM-4"),
            (("Attribute Values", "Item Attribute", "Size"), "attribute:Size"),
        ])
        self.queue_orders.assert_called_once_with("SO-1")
        self.assertEqual(result["queued"], 7)
        self.assertEqual(result["skipped"], [])
        self.frappe.db.commit.assert_called()
        self.sq.kick_worker.assert_called()

    def test_unsupported_and_non_failed_logs_are_skipped_with_a_reason(self):
        result = self._run(
            _log("L1", "Order Pull", "100001", doctype_name="Sales Order"),
            _log("L2", "Product Push", "ITEM-1", status="Success"),
            _log("L3", "Inventory Push", "Bulk Sync", doctype_name="Bin"),
            _log("L4", "Product Push", ""),
            _log("L5", "Remove from Magento", "ITEM-9", magento_id=""),
        )

        self.assertEqual(result["queued"], 0)
        reasons = {s["log"]: s["reason"] for s in result["skipped"]}
        self.assertEqual(set(reasons), {"L1", "L2", "L3", "L4", "L5"})
        self.assertIn("not sent to Magento", reasons["L1"])
        self.assertIn("Only failed logs", reasons["L2"])
        self.assertIn("does not name one document", reasons["L3"])
        self.assertIn("does not name one document", reasons["L4"])
        self.assertIn("No Magento product id", reasons["L5"])
        self.enqueue_product.assert_not_called()

    def test_item_that_no_longer_exists_is_skipped(self):
        self.frappe.db.exists.return_value = False
        result = self._run(_log("L1", "Product Push", "GONE"))
        self.assertEqual(result["queued"], 0)
        self.assertIn("no longer exists", result["skipped"][0]["reason"])

    def test_one_sales_order_selected_through_several_logs_is_queued_once(self):
        result = self._run(
            _log("L1", "Status Sync", "SO-1", doctype_name="Sales Order"),
            _log("L2", "Status Sync", "SO-1", doctype_name="Sales Order"),
        )
        self.queue_orders.assert_called_once_with("SO-1")
        self.assertEqual(result["queued"], 2)

    def test_sales_order_with_nothing_to_resend_is_reported(self):
        self.queue_orders.return_value = 0
        result = self._run(_log("L1", "Status Sync", "SO-1", doctype_name="Sales Order"))
        self.assertIn("already reached Magento", result["skipped"][0]["reason"])

    def test_accepts_json_string_and_empty_selection(self):
        self.assertEqual(self.qa.resync_from_logs("[]"), {"queued": 0, "skipped": []})
        self.frappe.get_all.return_value = []
        self.qa.resync_from_logs('["L1"]')
        self.assertEqual(self.frappe.get_all.call_args.kwargs["filters"], {"name": ["in", ["L1"]]})


class TestGuards(ActionsCase):

    def test_queue_actions_require_admin(self):
        self.guard.side_effect = PermissionError("no")
        for call in (
            lambda: self.qa.sync_now(),
            lambda: self.qa.retry_rows(["a"]),
            lambda: self.qa.discard_rows(["a"]),
            lambda: self.qa.get_queue_summary(),
            lambda: self.qa.resync_from_logs(["L1"]),
        ):
            with self.assertRaises(PermissionError):
                call()
        self.frappe.get_all.assert_not_called()
        self.frappe.db.count.assert_not_called()
        self.client_cls.assert_not_called()


if __name__ == "__main__":
    unittest.main()
