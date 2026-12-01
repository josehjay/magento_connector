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
            self.assertFalse(perm.get("create"), perm)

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


if __name__ == "__main__":
    unittest.main()
