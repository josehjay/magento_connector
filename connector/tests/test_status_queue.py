"""
Order updates (Sales Order / Delivery Note / Sales Invoice → Magento) go
through the Magento Sync Queue: hooks add rows, handlers send them.
"""

import unittest
from unittest.mock import MagicMock, patch

from connector.api.magento_client import MagentoAPIError, MagentoClient

QUEUE = "Magento Sync Queue"


def _doc(name, **values):
    doc = MagicMock()
    doc.name = name
    doc.get.side_effect = lambda key, *a: values.get(key)
    for k, v in values.items():
        setattr(doc, k, v)
    return doc


def _row(task_type, comment="c", source=("Sales Order", "SO-1"), expect=1, **extra):
    row = {
        "name": "r1",
        "task_type": task_type,
        "reference_doctype": "Sales Order",
        "reference_name": "SO-1",
        "group_key": "77",
        "last_tried_at": None,
        "details": {
            "magento_order_id": 77,
            "comment": comment,
            "source_doctype": source[0],
            "source_name": source[1],
            "expect_docstatus": expect,
        },
    }
    row.update(extra)
    return row


def _client(order=None):
    client = MagicMock()
    client.get_order.return_value = order if order is not None else {"state": "new", "status": "pending"}
    client.order_has_comment.side_effect = MagentoClient.order_has_comment
    return client


@patch("connector.sync.status_sync._is_sync_enabled", return_value=True)
class TestHooksAddRows(unittest.TestCase):

    @patch("connector.sync.status_sync.enqueue_task")
    @patch("connector.sync.status_sync.frappe")
    def test_so_submit_adds_order_status_row(self, mock_frappe, mock_enqueue, _e):
        from connector.sync.status_sync import on_sales_order_submit
        on_sales_order_submit(_doc("SO-1", magento_order_id="77"), "on_submit")

        self.assertEqual(mock_enqueue.call_args.args, ("Order Status", "Sales Order", "SO-1"))
        self.assertEqual(mock_enqueue.call_args.kwargs["group_key"], "77")
        self.assertEqual(mock_enqueue.call_args.kwargs["details"], {
            "magento_order_id": 77,
            "comment": "Order confirmed in ERPNext (Sales Order SO-1). Now being processed.",
            "source_doctype": "Sales Order",
            "source_name": "SO-1",
            "expect_docstatus": 1,
        })
        self.assertNotIn("replace_key", mock_enqueue.call_args.kwargs)

    @patch("connector.sync.status_sync.enqueue_task")
    @patch("connector.sync.status_sync._magento_orders_for_dn", return_value=[("SO-1", 77), ("SO-2", 78)])
    @patch("connector.sync.status_sync.frappe")
    def test_dn_submit_adds_one_row_per_magento_order(self, mock_frappe, _orders, mock_enqueue, _e):
        from connector.sync.status_sync import on_delivery_note_submit
        on_delivery_note_submit(_doc("DN-1", items=[], lr_no=""), "on_submit")

        self.assertEqual([c.args for c in mock_enqueue.call_args_list], [
            ("Order Status", "Sales Order", "SO-1"),
            ("Order Status", "Sales Order", "SO-2"),
        ])
        details = mock_enqueue.call_args_list[1].kwargs["details"]
        self.assertEqual((details["source_doctype"], details["source_name"]), ("Delivery Note", "DN-1"))
        self.assertTrue(details["comment"].startswith("Delivery Note DN-1 submitted in ERPNext"))

    @patch("connector.sync.status_sync.enqueue_task")
    @patch("connector.sync.status_sync._magento_orders_for_si", return_value=[("SO-1", 77)])
    @patch("connector.sync.status_sync.frappe")
    def test_si_cancel_adds_order_comment_row(self, mock_frappe, _orders, mock_enqueue, _e):
        from connector.sync.status_sync import on_sales_invoice_cancel
        on_sales_invoice_cancel(_doc("SINV-1"), "on_cancel")

        self.assertEqual(mock_enqueue.call_args.args, ("Order Comment", "Sales Order", "SO-1"))
        details = mock_enqueue.call_args.kwargs["details"]
        self.assertEqual(details["expect_docstatus"], 2)
        self.assertEqual(details["comment"], "Sales Invoice SINV-1 was cancelled in ERPNext.")

    @patch("connector.sync.status_sync.enqueue_task")
    @patch("connector.sync.status_sync.frappe")
    def test_so_cancel_drops_waiting_submit_row_then_adds_cancel(self, mock_frappe, mock_enqueue, _e):
        from connector.sync.status_sync import on_sales_order_cancel
        calls = []
        mock_frappe.utils.now_datetime.return_value = __import__("datetime").datetime(2026, 12, 1)
        mock_frappe.get_all.return_value = [
            {"name": "submit-row", "claimed_at": None,
             "details": '{"source_doctype": "Sales Order", "source_name": "SO-1"}'},
            {"name": "dn-row", "claimed_at": None,
             "details": '{"source_doctype": "Delivery Note", "source_name": "DN-1"}'},
        ]
        mock_frappe.db.delete.side_effect = lambda *a, **k: calls.append(("delete", a))
        mock_enqueue.side_effect = lambda *a, **k: calls.append(("enqueue", a))

        on_sales_order_cancel(_doc("SO-1", magento_order_id="77"), "on_cancel")

        self.assertEqual(calls, [
            ("delete", (QUEUE, {"name": ["in", ["submit-row"]]})),
            ("enqueue", ("Order Cancel", "Sales Order", "SO-1")),
        ])
        self.assertEqual(mock_frappe.get_all.call_args.kwargs["filters"]["task_type"], "Order Status")

    @patch("connector.sync.status_sync.enqueue_task")
    @patch("connector.sync.status_sync._magento_orders_for_si", return_value=[("SO-1", 77)])
    @patch("connector.sync.status_sync._magento_orders_for_dn", return_value=[("SO-1", 77)])
    @patch("connector.sync.status_sync.frappe")
    def test_hooks_never_call_frappe_enqueue(self, mock_frappe, _dn, _si, _enqueue, _e):
        from connector.sync import status_sync as ss
        mock_frappe.get_all.return_value = []
        so = _doc("SO-1", magento_order_id="77")
        ss.on_sales_order_submit(so, "on_submit")
        ss.on_sales_order_cancel(so, "on_cancel")
        ss.on_delivery_note_submit(_doc("DN-1", items=[], lr_no=""), "on_submit")
        ss.on_delivery_note_cancel(_doc("DN-1"), "on_cancel")
        ss.on_sales_invoice_submit(_doc("SINV-1", currency="KES", grand_total=10), "on_submit")
        ss.on_sales_invoice_cancel(_doc("SINV-1"), "on_cancel")
        mock_frappe.enqueue.assert_not_called()


@patch("connector.sync.status_sync.create_log")
@patch("connector.sync.status_sync._update_order_map_status")
@patch("connector.sync.status_sync.frappe")
class TestHandlers(unittest.TestCase):

    def _docstatus(self, mock_frappe, value):
        mock_frappe.db.get_value.return_value = value

    def test_status_dropped_when_source_cancelled(self, mock_frappe, *_):
        from connector.sync.queue_worker import TaskNoLongerApplies
        from connector.sync.status_sync import send_order_status
        self._docstatus(mock_frappe, 2)
        client = _client()

        with self.assertRaises(TaskNoLongerApplies):
            send_order_status(_row("Order Status"), client)
        client.get_order.assert_not_called()

    def test_status_dropped_when_source_deleted(self, mock_frappe, *_):
        from connector.sync.queue_worker import TaskNoLongerApplies
        from connector.sync.status_sync import send_order_comment
        self._docstatus(mock_frappe, None)

        with self.assertRaises(TaskNoLongerApplies):
            send_order_comment(_row("Order Comment", expect=2), _client())

    def test_status_skipped_when_comment_already_in_history(self, mock_frappe, *_):
        from connector.sync.status_sync import send_order_status
        self._docstatus(mock_frappe, 1)
        client = _client({"state": "processing", "status": "processing",
                          "status_histories": [{"comment": "c"}]})

        send_order_status(_row("Order Status"), client)

        client.update_order_status.assert_not_called()
        client.add_order_comment.assert_not_called()

    def test_already_posted_update_is_logged_and_mirrored(self, mock_frappe, mock_map, mock_log):
        from connector.sync.status_sync import send_order_status
        self._docstatus(mock_frappe, 1)
        client = _client({"state": "processing", "status": "processing",
                          "status_histories": [{"comment": "c"}]})

        send_order_status(_row("Order Status"), client)

        mock_map.assert_called_once_with(77, "processing")
        mock_frappe.db.set_value.assert_any_call(
            "Sales Order", "SO-1", "magento_order_status", "processing", update_modified=False
        )
        self.assertEqual(mock_log.call_args.kwargs["status"], "Success")
        self.assertTrue(mock_log.call_args.kwargs["response_payload"]["already_sent"])

    def test_already_posted_comment_on_closed_order_does_not_mirror(self, mock_frappe, mock_map, mock_log):
        from connector.sync.status_sync import send_order_status
        self._docstatus(mock_frappe, 1)
        client = _client({"state": "complete", "status": "complete",
                          "status_histories": [{"comment": "c"}]})

        send_order_status(_row("Order Status"), client)

        mock_map.assert_not_called()
        self.assertEqual(mock_log.call_args.kwargs["status"], "Success")

    def test_status_comment_only_when_order_complete(self, mock_frappe, mock_map, *_):
        from connector.sync.status_sync import send_order_status
        for closed in ("complete", "closed", "canceled"):
            mock_frappe.reset_mock()
            mock_map.reset_mock()
            self._docstatus(mock_frappe, 1)
            client = _client({"state": closed, "status": closed})

            send_order_status(_row("Order Status"), client)

            client.add_order_comment.assert_called_once_with(77, "c")
            client.update_order_status.assert_not_called()
            mock_map.assert_not_called()
            for c in mock_frappe.db.set_value.call_args_list:
                self.assertNotIn("magento_order_status", c.args, closed)

    def test_status_comment_only_unless_order_is_new_or_processing(self, mock_frappe, mock_map, mock_log):
        from connector.sync.status_sync import send_order_status
        for state, status in (("holded", "holded"), ("pending_payment", "pending_payment"),
                              ("payment_review", "fraud"), ("new", "custom_review")):
            mock_frappe.reset_mock()
            mock_map.reset_mock()
            self._docstatus(mock_frappe, 1)
            client = _client({"state": state, "status": status})

            send_order_status(_row("Order Status"), client)

            client.add_order_comment.assert_called_once_with(77, "c")
            client.update_order_status.assert_not_called()
            mock_map.assert_not_called()

    def test_status_update_allowed_for_new_pending_or_processing(self, mock_frappe, mock_map, mock_log):
        from connector.sync.status_sync import send_order_status
        for state, status in (("new", "pending"), ("processing", "processing")):
            self._docstatus(mock_frappe, 1)
            client = _client({"state": state, "status": status})

            send_order_status(_row("Order Status"), client)

            client.update_order_status.assert_called_once()

    def test_status_sets_processing_for_open_order(self, mock_frappe, mock_map, mock_log):
        from connector.sync.status_sync import send_order_status
        self._docstatus(mock_frappe, 1)
        client = _client({"state": "new", "status": "pending"})

        send_order_status(_row("Order Status"), client)

        client.update_order_status.assert_called_once_with(
            order_id=77, status="processing", comment="c", notify_customer=False
        )
        mock_frappe.db.set_value.assert_any_call(
            "Sales Order", "SO-1", "magento_order_status", "processing", update_modified=False
        )
        mock_map.assert_called_once_with(77, "processing")
        self.assertEqual(mock_log.call_args.kwargs["status"], "Success")

    def test_comment_resent_after_dead_worker_is_not_posted_twice(self, mock_frappe, *_):
        """A worker killed after the POST leaves no last_tried_at; the history check still applies."""
        from connector.sync.status_sync import send_order_comment
        self._docstatus(mock_frappe, 2)
        client = _client({"status_histories": [{"comment": "c"}]})

        send_order_comment(_row("Order Comment", expect=2, last_tried_at=None), client)

        client.get_order.assert_called_once_with(77)
        client.add_order_comment.assert_not_called()

    def test_comment_posted_when_not_in_history(self, mock_frappe, *_):
        from connector.sync.status_sync import send_order_comment
        self._docstatus(mock_frappe, 2)
        client = _client({"status_histories": []})

        send_order_comment(_row("Order Comment", expect=2), client)

        client.add_order_comment.assert_called_once_with(77, "c")

    def test_comment_retry_skips_when_already_posted(self, mock_frappe, *_):
        from connector.sync.status_sync import send_order_comment
        self._docstatus(mock_frappe, 2)
        client = _client({"status_histories": [{"comment": "c"}]})

        send_order_comment(_row("Order Comment", expect=2, last_tried_at="2026-12-01 10:00:00"), client)

        client.add_order_comment.assert_not_called()

    def test_cancel_false_is_a_rejection(self, mock_frappe, *_):
        from connector.sync.status_sync import send_order_cancel
        self._docstatus(mock_frappe, 2)
        client = _client()
        client.cancel_order.return_value = False

        with self.assertRaises(MagentoAPIError) as ctx:
            send_order_cancel(_row("Order Cancel", comment="", expect=2), client)
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertFalse(ctx.exception.is_unavailable)

    def test_cancel_treats_already_cancelled_order_as_done(self, mock_frappe, mock_map, mock_log):
        """Also after a dead worker, when no last_tried_at was recorded."""
        from connector.sync.status_sync import send_order_cancel
        self._docstatus(mock_frappe, 2)
        client = _client({"state": "canceled", "status": "canceled"})

        send_order_cancel(_row("Order Cancel", comment="", expect=2, last_tried_at=None), client)

        client.cancel_order.assert_not_called()
        mock_map.assert_called_once_with(77, "canceled")

    def test_cancel_success_mirrors_status(self, mock_frappe, mock_map, mock_log):
        from connector.sync.status_sync import send_order_cancel
        self._docstatus(mock_frappe, 2)
        client = _client()
        client.cancel_order.return_value = True

        send_order_cancel(_row("Order Cancel", comment="", expect=2), client)

        client.cancel_order.assert_called_once_with(77)
        mock_map.assert_called_once_with(77, "canceled")
        mock_frappe.db.set_value.assert_any_call(
            "Sales Order", "SO-1", "magento_order_status", "canceled", update_modified=False
        )

    def test_handlers_let_outage_errors_through(self, mock_frappe, *_):
        from connector.sync.status_sync import send_order_status
        self._docstatus(mock_frappe, 1)
        client = _client()
        err = MagentoAPIError("x")
        client.get_order.side_effect = err

        with self.assertRaises(MagentoAPIError) as ctx:
            send_order_status(_row("Order Status"), client)
        self.assertIs(ctx.exception, err)

    def test_rejection_writes_failed_status_log(self, mock_frappe, mock_map, mock_log):
        from connector.sync.queue_worker import HANDLERS
        import connector.sync.status_sync  # noqa: F401
        HANDLERS["Order Comment"].on_rejected(_row("Order Comment"), MagentoAPIError("bad", 400))
        kwargs = mock_log.call_args.kwargs
        self.assertEqual((kwargs["operation"], kwargs["status"]), ("Status Sync", "Failed"))
        self.assertIn("400", kwargs["error_message"])


import datetime as _dt

RESYNC_NOW = _dt.datetime(2026, 12, 2, 9, 0, 0)


def _resync_frappe(mock_frappe, sales_orders=(), dns=(), sis=(), waiting=()):
    mock_frappe.utils.now_datetime.return_value = RESYNC_NOW
    mock_frappe.throw.side_effect = RuntimeError

    def get_all(doctype, **kwargs):
        if doctype == "Sales Order":
            return [dict(r) for r in sales_orders]
        if doctype == QUEUE:
            return [dict(r) for r in waiting]
        raise AssertionError(doctype)

    def sql(query, values=None, as_dict=False):
        if "`tabDelivery Note`" in query:
            return [dict(r) for r in dns]
        if "`tabSales Invoice`" in query:
            return [dict(r) for r in sis]
        raise AssertionError(query)

    mock_frappe.get_all.side_effect = get_all
    mock_frappe.db.sql.side_effect = sql
    mock_frappe.get_doc.side_effect = lambda doctype, name: _doc(name, doctype=doctype)


def _t(hours_ago):
    return RESYNC_NOW - _dt.timedelta(hours=hours_ago)


class TestResyncOrderUpdates(unittest.TestCase):

    SOS = [
        {"name": "SO-NEW", "docstatus": 1, "modified": _t(5), "magento_order_status": ""},
        {"name": "SO-DONE", "docstatus": 1, "modified": _t(4), "magento_order_status": "processing"},
        {"name": "SO-CXL", "docstatus": 2, "modified": _t(3), "magento_order_status": "processing"},
        {"name": "SO-CXL-DONE", "docstatus": 2, "modified": _t(2), "magento_order_status": "canceled"},
    ]
    DNS = [{"name": "DN-1", "docstatus": 1, "modified": _t(6)},
           {"name": "DN-WAITING", "docstatus": 1, "modified": _t(1)}]
    SIS = [{"name": "SI-1", "docstatus": 2, "modified": _t(7)}]
    WAITING = [{"details": '{"source_doctype": "Delivery Note", "source_name": "DN-WAITING", "expect_docstatus": 1}'}]

    def _hooks(self):
        names = ("on_sales_order_submit", "on_sales_order_cancel", "on_delivery_note_submit",
                 "on_delivery_note_cancel", "on_sales_invoice_submit", "on_sales_invoice_cancel")
        patches = {n: patch(f"connector.sync.status_sync.{n}") for n in names}
        mocks = {n: p.start() for n, p in patches.items()}
        for p in patches.values():
            self.addCleanup(p.stop)
        return mocks

    @patch("connector.sync.status_sync._is_sync_enabled", return_value=True)
    @patch("connector.sync.status_sync.frappe")
    def test_preview_counts_without_queuing(self, mock_frappe, _on):
        from connector.sync.status_sync import resync_order_updates
        hooks = self._hooks()
        _resync_frappe(mock_frappe, self.SOS, self.DNS, self.SIS, self.WAITING)

        result = resync_order_updates(14, dry_run=True)

        self.assertEqual(result, {"days": 14, "sales_orders": 2, "delivery_notes": 1,
                                  "sales_invoices": 1, "total": 4, "queued": False})
        for hook in hooks.values():
            hook.assert_not_called()

    @patch("connector.sync.status_sync._is_sync_enabled", return_value=True)
    @patch("connector.sync.status_sync.frappe")
    def test_queues_through_the_hooks_oldest_first(self, mock_frappe, _on):
        from connector.sync.status_sync import resync_order_updates
        hooks = self._hooks()
        calls = []
        for name, hook in hooks.items():
            hook.side_effect = lambda doc, method, _n=name: calls.append((_n, doc.name, method))
        _resync_frappe(mock_frappe, self.SOS, self.DNS, self.SIS, self.WAITING)

        result = resync_order_updates(14)

        self.assertEqual(calls, [
            ("on_sales_invoice_cancel", "SI-1", "resync"),
            ("on_delivery_note_submit", "DN-1", "resync"),
            ("on_sales_order_submit", "SO-NEW", "resync"),
            ("on_sales_order_cancel", "SO-CXL", "resync"),
        ])
        self.assertTrue(result["queued"])
        self.assertEqual(result["total"], 4)
        mock_frappe.db.commit.assert_called()

    @patch("connector.sync.status_sync._is_sync_enabled", return_value=True)
    @patch("connector.sync.status_sync.frappe")
    def test_window_starts_n_days_back(self, mock_frappe, _on):
        from connector.sync.status_sync import resync_order_updates
        self._hooks()
        _resync_frappe(mock_frappe)

        resync_order_updates(30, dry_run=True)

        since = RESYNC_NOW - _dt.timedelta(days=30)
        so_call = [c for c in mock_frappe.get_all.call_args_list if c.args[0] == "Sales Order"][0]
        self.assertEqual(so_call.kwargs["filters"]["modified"], [">=", since])
        self.assertEqual(so_call.kwargs["filters"]["docstatus"], ["in", [1, 2]])
        for c in mock_frappe.db.sql.call_args_list:
            self.assertEqual(c.args[1]["since"], since)

    @patch("connector.sync.status_sync._is_sync_enabled", return_value=True)
    @patch("connector.sync.status_sync.frappe")
    def test_days_must_be_between_1_and_365(self, mock_frappe, _on):
        from connector.sync.status_sync import resync_order_updates
        _resync_frappe(mock_frappe)
        for days in (0, -1, 366, "abc"):
            with self.assertRaises(RuntimeError, msg=days):
                resync_order_updates(days, dry_run=True)

    @patch("connector.sync.status_sync._is_sync_enabled", return_value=False)
    @patch("connector.sync.status_sync.frappe")
    def test_refuses_while_sync_is_off(self, mock_frappe, _off):
        from connector.sync.status_sync import resync_order_updates
        _resync_frappe(mock_frappe, self.SOS)
        with self.assertRaises(RuntimeError):
            resync_order_updates(14)


class TestRegistrationAndWrapper(unittest.TestCase):

    def test_handlers_registered(self):
        import connector.sync.status_sync  # noqa: F401
        from connector.sync.queue_worker import HANDLERS
        for task_type in ("Order Status", "Order Comment", "Order Cancel"):
            self.assertIn(task_type, HANDLERS)
            self.assertIsNotNone(HANDLERS[task_type].on_rejected)

    @patch("connector.sync.status_sync.enqueue_task")
    def test_old_job_targets_queue_rows(self, mock_enqueue):
        """RQ jobs queued before the deploy still name these; they now add queue rows."""
        from connector.sync import status_sync as ss
        ss._push_processing_comment("SO-1", 77, "processing note")
        ss._push_order_comment("SO-1", 77, "plain note")
        ss.cancel_magento_order("SO-1", 77)

        calls = [(c.args, c.kwargs["details"]) for c in mock_enqueue.call_args_list]
        self.assertEqual([c[0] for c in calls], [
            ("Order Status", "Sales Order", "SO-1"),
            ("Order Comment", "Sales Order", "SO-1"),
            ("Order Cancel", "Sales Order", "SO-1"),
        ])
        for _args, details in calls:
            self.assertEqual(details["magento_order_id"], 77)
            self.assertIsNone(details["expect_docstatus"])
        self.assertEqual(calls[0][1]["comment"], "processing note")
        self.assertEqual(mock_enqueue.call_args_list[0].kwargs["group_key"], "77")

if __name__ == "__main__":
    unittest.main()
