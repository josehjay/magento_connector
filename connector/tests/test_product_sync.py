"""
Unit tests for product_sync.py
"""

import unittest
from unittest.mock import MagicMock, patch

from connector.api.magento_client import MagentoAPIError


MOCK_ITEM = {
    "item_code": "TEST-SKU-001",
    "item_name": "Test Product",
    "description": "A test product description",
    "is_sales_item": 1,
    "sync_to_magento": 1,
    "disabled": 0,
    "weight_per_unit": 1.5,
    "magento_product_id": None,
    "magento_last_synced_on": None,
    "magento_sync_error": "",
}


def _mock_item(**overrides):
    """Item MagicMock with .get() returning real field values (not nested mocks)."""
    data = {**MOCK_ITEM, **overrides}
    item = MagicMock(**data)
    item.get.side_effect = lambda key, *a, **k: data.get(key)
    return item


class TestProductSync(unittest.TestCase):

    @patch("connector.sync.product_sync.frappe")
    @patch("connector.sync.product_sync.MagentoClient")
    @patch("connector.sync.product_sync.upsert_map")
    @patch("connector.sync.product_sync.create_log")
    @patch("connector.sync.product_sync._get_item_price")
    @patch("connector.sync.product_sync._pull_magento_data_for_item")
    def test_push_new_item_creates_product(
        self,
        mock_pull,
        mock_price,
        mock_log,
        mock_upsert,
        mock_client_cls,
        mock_frappe,
    ):
        """push_item_to_magento should call create_product when Magento has no such SKU (404)."""
        mock_frappe.db.get_single_value.return_value = True
        mock_frappe.get_doc.return_value = _mock_item()
        mock_frappe.get_single.return_value = MagicMock(
            price_list="Standard Selling",
            magento_item_groups=[],
        )
        mock_price.return_value = 99.99
        mock_pull.return_value = {}

        mock_client = MagicMock()
        mock_client.get_product.side_effect = MagentoAPIError("not found", status_code=404)
        mock_client.create_product.return_value = {"id": 101, "sku": "TEST-SKU-001"}
        mock_client_cls.return_value = mock_client

        from connector.sync.product_sync import push_item_to_magento
        push_item_to_magento("TEST-SKU-001")

        mock_client.create_product.assert_called_once()
        mock_client.update_product.assert_not_called()
        mock_upsert.assert_called_once_with(
            "TEST-SKU-001",
            101,
            "TEST-SKU-001",
            status="Synced",
        )

    @patch("connector.sync.product_sync.frappe")
    @patch("connector.sync.product_sync.MagentoClient")
    @patch("connector.sync.product_sync.upsert_map")
    @patch("connector.sync.product_sync.create_log")
    @patch("connector.sync.product_sync._get_item_price")
    @patch("connector.sync.product_sync._pull_magento_data_for_item")
    def test_push_existing_item_updates_product(
        self,
        mock_pull,
        mock_price,
        mock_log,
        mock_upsert,
        mock_client_cls,
        mock_frappe,
    ):
        """push_item_to_magento should call update_product when Magento already has the SKU."""
        mock_frappe.db.get_single_value.return_value = True
        mock_frappe.get_doc.return_value = _mock_item()
        mock_frappe.get_single.return_value = MagicMock(price_list="Standard Selling")
        mock_price.return_value = 49.99
        mock_pull.return_value = {}

        mock_client = MagicMock()
        mock_client.get_product.return_value = {
            "sku": "TEST-SKU-001",
            "id": 77,
            "custom_attributes": [],
            "extension_attributes": {},
        }
        mock_client.update_product.return_value = {"id": 77, "sku": "TEST-SKU-001"}
        mock_client_cls.return_value = mock_client

        from connector.sync.product_sync import push_item_to_magento
        push_item_to_magento("TEST-SKU-001")

        mock_client.update_product.assert_called_once()
        mock_client.create_product.assert_not_called()

    @patch("connector.sync.product_sync.frappe")
    @patch("connector.sync.product_sync.MagentoClient")
    @patch("connector.sync.product_sync.upsert_map")
    @patch("connector.sync.product_sync.create_log")
    @patch("connector.sync.product_sync._get_item_price")
    @patch("connector.sync.product_sync._pull_magento_data_for_item")
    def test_update_sends_only_erpnext_owned_fields(
        self,
        mock_pull,
        mock_price,
        mock_log,
        mock_upsert,
        mock_client_cls,
        mock_frappe,
    ):
        """
        Updating an existing Magento product sends only ERPNext-owned fields.
        Attribute set (e.g. "Books"), visibility, descriptions, categories,
        images, stock and Magento-filled attributes are omitted so Magento
        keeps them. ERPNext's name/price still win.
        """
        mock_frappe.db.get_single_value.return_value = True
        mock_frappe.get_doc.return_value = _mock_item()
        mock_frappe.get_single.return_value = MagicMock(
            price_list="Standard Selling",
            magento_item_groups=[],
        )
        mock_price.return_value = 49.99
        mock_pull.return_value = {}

        mock_client = MagicMock()
        mock_client.get_product.return_value = {
            "sku": "TEST-SKU-001",
            "id": 77,
            "name": "Stale Magento-side Name",
            "price": 999.0,
            "media_gallery_entries": [{"id": 1, "file": "/a/b/existing.jpg"}],
            "custom_attributes": [
                {"attribute_code": "description", "value": "old description"},
                {"attribute_code": "some_magento_only_attr", "value": "keep me"},
            ],
            "extension_attributes": {
                "category_links": [{"category_id": "42"}],
                "stock_item": {"qty": 5, "is_in_stock": True},
            },
        }
        mock_client.update_product.return_value = {"id": 77, "sku": "TEST-SKU-001"}
        mock_client_cls.return_value = mock_client

        from connector.sync.product_sync import push_item_to_magento
        push_item_to_magento("TEST-SKU-001")

        sent_payload = mock_client.update_product.call_args.args[1]

        # ERPNext wins for the fields it owns.
        self.assertEqual(sent_payload["name"], MOCK_ITEM["item_name"])
        self.assertEqual(sent_payload["price"], 49.99)
        self.assertEqual(sent_payload["sku"], "TEST-SKU-001")
        self.assertEqual(sent_payload["weight"], 1.5)

        # Everything Magento owns is left out, so the PUT cannot reset it.
        for magento_owned in (
            "attribute_set_id",
            "visibility",
            "extension_attributes",
            "custom_attributes",
            "media_gallery_entries",
        ):
            self.assertNotIn(magento_owned, sent_payload)

    @patch("connector.sync.product_sync._get_variant_attributes")
    @patch("connector.sync.product_sync._get_item_price")
    @patch("connector.sync.product_sync.frappe")
    def test_update_payload_keeps_variant_option_attributes(
        self, mock_frappe, mock_price, mock_variant_attrs
    ):
        """Variants still send their configurable option attributes on update."""
        mock_frappe.get_single.return_value = MagicMock(price_list="Standard Selling", magento_item_groups=[])
        mock_price.return_value = 10.0
        mock_variant_attrs.return_value = [{"attribute_code": "size", "value": "A4"}]

        from connector.sync.product_sync import _build_update_payload
        payload = _build_update_payload(_mock_item(variant_of="TEMPLATE-1"))

        self.assertEqual(payload["custom_attributes"], [{"attribute_code": "size", "value": "A4"}])
        self.assertNotIn("attribute_set_id", payload)

    @patch("connector.sync.product_sync._is_sync_enabled", return_value=False)
    @patch("connector.sync.product_sync.frappe")
    def test_skips_when_sync_disabled(self, mock_frappe, _mock_enabled):
        """push_item_to_magento should exit early when sync is disabled."""
        # The switch now lives in connector.utils, so patch the module alias.

        from connector.sync.product_sync import push_item_to_magento
        push_item_to_magento("TEST-SKU-001")

        mock_frappe.get_doc.assert_not_called()

    @patch("connector.sync.product_sync.frappe")
    def test_skips_item_with_sync_to_magento_false(self, mock_frappe):
        """push_item_to_magento should skip items with sync_to_magento=0."""
        mock_frappe.db.get_single_value.return_value = True
        mock_frappe.get_doc.return_value = _mock_item(sync_to_magento=0)

        with patch("connector.sync.product_sync.MagentoClient") as mock_client_cls:
            from connector.sync.product_sync import push_item_to_magento
            push_item_to_magento("TEST-SKU-001")
            mock_client_cls.assert_not_called()

    @patch("connector.sync.product_sync.disable_in_magento")
    @patch("connector.sync.product_sync.get_magento_product_id")
    @patch("connector.sync.product_sync.frappe")
    def test_push_skips_disabled_item_and_disables_magento_if_mapped(
        self, mock_frappe, mock_get_id, mock_disable
    ):
        """Disabled Items are not synced; mapped ones are disabled in Magento."""
        mock_frappe.db.get_single_value.return_value = True
        mock_frappe.db.exists.return_value = True
        mock_get_id.return_value = 101
        mock_frappe.get_doc.return_value = _mock_item(disabled=1)

        from connector.sync.product_sync import push_item_to_magento
        push_item_to_magento("TEST-SKU-001")

        mock_disable.assert_called_once_with("TEST-SKU-001", strict=True)

    @patch("connector.sync.product_sync.drop_tasks")
    @patch("connector.sync.product_sync.enqueue_task")
    @patch("connector.sync.product_sync.get_magento_product_id")
    @patch("connector.sync.product_sync.frappe")
    def test_item_save_disabled_adds_disable_row_and_drops_stock_row(
        self, mock_frappe, mock_get_id, mock_enqueue, mock_drop
    ):
        """Disabling a synced Item queues a Magento disable (not a push) and drops its stock row."""
        mock_frappe.db.get_single_value.return_value = True
        mock_frappe.db.exists.return_value = True
        mock_get_id.return_value = 101
        doc = MagicMock(item_code="TEST-SKU-001")
        doc.get.side_effect = lambda key, *a, **k: {
            "item_code": "TEST-SKU-001",
            "name": "TEST-SKU-001",
            "disabled": 1,
            "sync_to_magento": 1,
            "item_group": "Products",
        }.get(key)

        from connector.sync.product_sync import on_item_save
        on_item_save(doc, "on_update")

        mock_frappe.enqueue.assert_not_called()
        self.assertEqual(mock_enqueue.call_args.args, ("Product Disable", "Item", "TEST-SKU-001"))
        self.assertEqual(mock_enqueue.call_args.kwargs["replace_key"], "product:TEST-SKU-001")
        mock_drop.assert_called_once_with(["stock:TEST-SKU-001"])

    @patch("connector.sync.product_sync.delete_map")
    @patch("connector.sync.product_sync.create_log")
    @patch("connector.sync.product_sync.get_magento_product_id")
    @patch("connector.sync.product_sync.MagentoClient")
    @patch("connector.sync.product_sync.frappe")
    def test_disable_in_magento_deletes_product_and_map(
        self, mock_frappe, mock_client_cls, mock_get_id, mock_log, mock_delete_map
    ):
        """Disabling an Item removes its Magento product and map immediately."""
        mock_frappe.db.get_single_value.return_value = True
        mock_frappe.db.exists.return_value = True
        mock_frappe.db.get_value.side_effect = [
            1,  # Item.disabled check
            {"magento_product_id": 101, "magento_sku": "ALT-SKU"},
        ]
        mock_get_id.return_value = 101
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client

        from connector.sync.product_sync import disable_in_magento
        disable_in_magento("TEST-SKU-001")

        mock_client.delete_product.assert_called_once_with("ALT-SKU")
        mock_client.update_product.assert_not_called()
        mock_delete_map.assert_called_once_with("TEST-SKU-001")
        mock_frappe.db.set_value.assert_called_once()
        self.assertEqual(mock_log.call_args.kwargs.get("operation"), "Remove from Magento")
        self.assertEqual(mock_log.call_args.kwargs.get("status"), "Success")

    @patch("connector.sync.product_sync.delete_map")
    @patch("connector.sync.product_sync.create_log")
    @patch("connector.sync.product_sync.get_magento_product_id")
    @patch("connector.sync.product_sync.MagentoClient")
    @patch("connector.sync.product_sync.frappe")
    def test_disable_in_magento_keeps_map_when_delete_fails(
        self, mock_frappe, mock_client_cls, mock_get_id, mock_log, mock_delete_map
    ):
        """A failed delete keeps the map (cleanup retries) and hides the product."""
        mock_frappe.db.get_single_value.return_value = True
        mock_frappe.db.exists.return_value = True
        mock_frappe.db.get_value.side_effect = [
            1,
            {"magento_product_id": 101, "magento_sku": "TEST-SKU-001"},
        ]
        mock_get_id.return_value = 101
        mock_client = MagicMock()
        mock_client.delete_product.side_effect = MagentoAPIError("boom", status_code=500)
        mock_client_cls.return_value = mock_client

        from connector.sync.product_sync import disable_in_magento
        disable_in_magento("TEST-SKU-001")

        mock_client.update_product.assert_called_once_with("TEST-SKU-001", {"status": 2})
        mock_delete_map.assert_not_called()
        self.assertEqual(mock_log.call_args.kwargs.get("status"), "Failed")

    @patch("connector.sync.product_sync.delete_map")
    @patch("connector.sync.product_sync.MagentoClient")
    @patch("connector.sync.product_sync.frappe")
    def test_disable_in_magento_skips_reenabled_item(
        self, mock_frappe, mock_client_cls, mock_delete_map
    ):
        """A job queued before the Item was re-enabled must not delete anything."""
        mock_frappe.db.get_single_value.return_value = True
        mock_frappe.db.exists.return_value = True
        mock_frappe.db.get_value.return_value = 0  # Item.disabled

        from connector.sync.product_sync import disable_in_magento
        disable_in_magento("TEST-SKU-001")

        mock_client_cls.assert_not_called()
        mock_delete_map.assert_not_called()

    @patch("connector.sync.product_sync.drop_tasks")
    @patch("connector.sync.product_sync.enqueue_task")
    @patch("connector.sync.product_sync.frappe")
    def test_item_trash_row_carries_id_and_sku(self, mock_frappe, mock_enqueue, _drop):
        """Maps are deleted before Frappe's link check; the queue row keeps the old id/sku."""
        mock_frappe.db.get_single_value.return_value = True
        mock_frappe.db.get_value.return_value = {"magento_product_id": 55, "magento_sku": "ITEM-1"}
        doc = MagicMock()
        doc.get.side_effect = lambda key, *a, **k: {
            "item_code": "TEST-SKU-002",
            "sync_to_magento": 1,
        }.get(key)

        from connector.sync.product_sync import on_item_trash
        on_item_trash(doc, "on_trash")

        mock_frappe.db.delete.assert_any_call("Magento Product Map", {"item_code": "TEST-SKU-002"})
        mock_frappe.db.delete.assert_any_call("Remote Site Product Map", {"item_code": "TEST-SKU-002"})
        mock_frappe.db.commit.assert_not_called()
        mock_frappe.enqueue.assert_not_called()
        self.assertEqual(mock_enqueue.call_args.args, ("Product Remove", "Item", "TEST-SKU-002"))
        self.assertEqual(
            mock_enqueue.call_args.kwargs["details"],
            {"magento_product_id": 55, "magento_sku": "ITEM-1"},
        )

    @patch("connector.sync.product_sync.frappe")
    def test_on_item_trash_deletes_maps_when_magento_disabled(self, mock_frappe):
        """Even with the Magento integration off, the maps must not block deletion."""
        mock_frappe.db.get_single_value.return_value = False
        mock_frappe.db.get_value.return_value = None
        doc = MagicMock()
        doc.get.side_effect = lambda key, *a, **k: {"item_code": "TEST-SKU-003"}.get(key)

        from connector.sync.product_sync import on_item_trash
        with patch("connector.sync.product_sync.enqueue_task") as mock_enqueue:
            on_item_trash(doc, "on_trash")

        mock_frappe.db.delete.assert_any_call("Magento Product Map", {"item_code": "TEST-SKU-003"})
        mock_enqueue.assert_not_called()

    @patch("connector.sync.product_sync.frappe")
    @patch("connector.sync.product_sync.delete_map")
    @patch("connector.sync.product_sync.get_magento_product_id")
    @patch("connector.sync.product_sync.create_log")
    @patch("connector.sync.product_sync.MagentoClient")
    def test_remove_from_magento_skips_item_field_clear_if_item_deleted(
        self,
        mock_client_cls,
        mock_log,
        mock_get_id,
        mock_delete_map,
        mock_frappe,
    ):
        """remove_from_magento should not call set_value when Item row is gone."""
        mock_get_id.return_value = 101
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client
        mock_frappe.db.get_value.return_value = {
            "magento_product_id": 101,
            "magento_sku": "TEST-SKU-001",
        }
        mock_frappe.db.exists.side_effect = lambda dt, name: dt == "Magento Product Map"

        from connector.sync.product_sync import remove_from_magento
        remove_from_magento("TEST-SKU-001")

        mock_client.delete_product.assert_called_once_with("TEST-SKU-001")
        mock_frappe.db.set_value.assert_not_called()
        mock_frappe.db.commit.assert_called_once()
        mock_delete_map.assert_called_once_with("TEST-SKU-001")

    @patch("connector.sync.product_sync.frappe")
    @patch("connector.sync.product_sync.delete_map")
    @patch("connector.sync.product_sync.get_magento_product_id")
    @patch("connector.sync.product_sync.create_log")
    @patch("connector.sync.product_sync.MagentoClient")
    def test_remove_from_magento_uses_mapped_sku(
        self,
        mock_client_cls,
        mock_log,
        mock_get_id,
        mock_delete_map,
        mock_frappe,
    ):
        """Deletion must use magento_sku from the map when it differs from item_code."""
        mock_get_id.return_value = 55
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client
        mock_frappe.db.get_value.return_value = {
            "magento_product_id": 55,
            "magento_sku": "ALT-SKU",
        }
        mock_frappe.db.exists.return_value = False

        from connector.sync.product_sync import remove_from_magento
        remove_from_magento("TEST-SKU-001")

        mock_client.delete_product.assert_called_once_with("ALT-SKU")
        mock_delete_map.assert_called_once_with("TEST-SKU-001")


class TestGetItemsNeedingFullSync(unittest.TestCase):
    """
    _get_items_needing_full_sync must skip items already "Synced" and
    unchanged (whether that came from a real push or Rebuild Product Maps),
    retry "Failed" items under the retry cap, and respect the "Item Groups
    to Sync" filter.
    """

    @staticmethod
    def _wire_get_all(mock_frappe, items, map_rows):
        mock_frappe.utils.get_datetime.side_effect = lambda v: v

        def side_effect(doctype, **kwargs):
            if doctype == "Item":
                return items
            if doctype == "Magento Product Map":
                return map_rows
            return []
        mock_frappe.get_all.side_effect = side_effect

    @patch("connector.sync.product_sync.frappe")
    def test_skips_synced_unchanged_item(self, mock_frappe):
        mock_frappe.get_single.return_value = MagicMock(magento_item_groups=[])
        items = [{
            "item_code": "A", "modified": "2026-01-01 00:00:00",
            "magento_last_synced_on": "2026-01-02 00:00:00",
            "has_variants": 0, "variant_of": None,
        }]
        map_rows = [{
            "item_code": "A", "sync_status": "Synced", "retry_count": 0,
            "last_synced_on": "2026-01-02 00:00:00",
        }]
        self._wire_get_all(mock_frappe, items, map_rows)

        from connector.sync.product_sync import _get_items_needing_full_sync
        self.assertEqual(_get_items_needing_full_sync(), [])

    @patch("connector.sync.product_sync.frappe")
    def test_includes_synced_item_edited_since_last_sync(self, mock_frappe):
        mock_frappe.get_single.return_value = MagicMock(magento_item_groups=[])
        items = [{
            "item_code": "A", "modified": "2026-01-03 00:00:00",
            "magento_last_synced_on": "2026-01-02 00:00:00",
            "has_variants": 0, "variant_of": None,
        }]
        map_rows = [{
            "item_code": "A", "sync_status": "Synced", "retry_count": 0,
            "last_synced_on": "2026-01-02 00:00:00",
        }]
        self._wire_get_all(mock_frappe, items, map_rows)

        from connector.sync.product_sync import _get_items_needing_full_sync
        self.assertEqual(_get_items_needing_full_sync(), ["A"])

    @patch("connector.sync.product_sync.frappe")
    def test_skips_when_map_last_synced_is_newer_than_modified(self, mock_frappe):
        """Connector metadata must not keep an item permanently stale."""
        mock_frappe.get_single.return_value = MagicMock(magento_item_groups=[])
        items = [{
            "item_code": "A", "modified": "2026-01-01 00:00:00",
            # Stale/buggy Item field after a sync that bumped modified.
            "magento_last_synced_on": "2026-01-01 00:00:00",
            "has_variants": 0, "variant_of": None,
        }]
        map_rows = [{
            "item_code": "A", "sync_status": "Synced", "retry_count": 0,
            "last_synced_on": "2026-01-02 00:00:00",
        }]
        self._wire_get_all(mock_frappe, items, map_rows)

        from connector.sync.product_sync import _get_items_needing_full_sync
        self.assertEqual(_get_items_needing_full_sync(), [])

    @patch("connector.sync.product_sync.frappe")
    def test_includes_never_synced_item(self, mock_frappe):
        mock_frappe.get_single.return_value = MagicMock(magento_item_groups=[])
        items = [{
            "item_code": "A", "modified": "2026-01-01 00:00:00",
            "magento_last_synced_on": None,
            "has_variants": 0, "variant_of": None,
        }]
        self._wire_get_all(mock_frappe, items, [])  # no map row at all

        from connector.sync.product_sync import _get_items_needing_full_sync
        self.assertEqual(_get_items_needing_full_sync(), ["A"])

    @patch("connector.sync.product_sync.frappe")
    def test_includes_pending_item(self, mock_frappe):
        mock_frappe.get_single.return_value = MagicMock(magento_item_groups=[])
        items = [{
            "item_code": "A", "modified": "2026-01-01 00:00:00",
            "magento_last_synced_on": None,
            "has_variants": 0, "variant_of": None,
        }]
        map_rows = [{"item_code": "A", "sync_status": "Pending", "retry_count": 0}]
        self._wire_get_all(mock_frappe, items, map_rows)

        from connector.sync.product_sync import _get_items_needing_full_sync
        self.assertEqual(_get_items_needing_full_sync(), ["A"])

    @patch("connector.sync.product_sync.frappe")
    def test_retries_failed_item_under_the_retry_cap(self, mock_frappe):
        mock_frappe.get_single.return_value = MagicMock(magento_item_groups=[])
        items = [{
            "item_code": "A", "modified": "2026-01-01 00:00:00",
            "magento_last_synced_on": None,
            "has_variants": 0, "variant_of": None,
        }]
        map_rows = [{"item_code": "A", "sync_status": "Failed", "retry_count": 3}]
        self._wire_get_all(mock_frappe, items, map_rows)

        from connector.sync.product_sync import _get_items_needing_full_sync
        self.assertEqual(_get_items_needing_full_sync(), ["A"])

    @patch("connector.sync.product_sync.frappe")
    def test_full_sync_includes_failed_items_past_old_limit(self, mock_frappe):
        mock_frappe.get_single.return_value = MagicMock(magento_item_groups=[])
        items = [{
            "item_code": "A", "modified": "2026-01-01 00:00:00",
            "magento_last_synced_on": None,
            "has_variants": 0, "variant_of": None,
        }]
        map_rows = [{"item_code": "A", "sync_status": "Failed", "retry_count": 99}]
        self._wire_get_all(mock_frappe, items, map_rows)

        from connector.sync.product_sync import _get_items_needing_full_sync
        self.assertEqual(_get_items_needing_full_sync(), ["A"])

    @patch("connector.sync.product_sync.frappe")
    def test_respects_item_groups_to_sync_filter(self, mock_frappe):
        mock_frappe.get_single.return_value = MagicMock(
            magento_item_groups=[MagicMock(item_group="Books")]
        )
        captured_filters = {}

        def side_effect(doctype, **kwargs):
            if doctype == "Item":
                captured_filters.update(kwargs.get("filters") or {})
            return []
        mock_frappe.get_all.side_effect = side_effect

        from connector.sync.product_sync import _get_items_needing_full_sync
        _get_items_needing_full_sync()

        self.assertEqual(captured_filters.get("item_group"), ["in", ["Books"]])
        self.assertEqual(captured_filters.get("disabled"), 0)

    @patch("connector.sync.product_sync.frappe")
    def test_excludes_disabled_items(self, mock_frappe):
        mock_frappe.get_single.return_value = MagicMock(magento_item_groups=[])
        captured_filters = {}

        def side_effect(doctype, **kwargs):
            if doctype == "Item":
                captured_filters.update(kwargs.get("filters") or {})
            return []
        mock_frappe.get_all.side_effect = side_effect

        from connector.sync.product_sync import _get_items_needing_full_sync
        _get_items_needing_full_sync()

        self.assertEqual(captured_filters.get("disabled"), 0)


def _strict_frappe(mock_frappe, item):
    mock_frappe.db.get_single_value.return_value = True
    mock_frappe.db.exists.return_value = True
    mock_frappe.get_doc.return_value = item
    mock_frappe.get_single.return_value = MagicMock(price_list="Standard Selling", magento_item_groups=[])


def _client(existing=None):
    client = MagicMock()
    if existing is None:
        client.get_product.side_effect = MagentoAPIError("not found", status_code=404)
    else:
        client.get_product.return_value = existing
    client.create_product.return_value = {"id": 101, "sku": "TEST-SKU-001"}
    client.update_product.return_value = {"id": 101, "sku": "TEST-SKU-001"}
    return client


@patch("connector.sync.product_sync._pull_magento_data_for_item", return_value={})
@patch("connector.sync.product_sync._get_item_price", return_value=10.0)
@patch("connector.sync.product_sync.create_log")
@patch("connector.sync.product_sync.upsert_map")
class TestStrictPush(unittest.TestCase):

    def _synced_calls(self, mock_upsert):
        return [c for c in mock_upsert.call_args_list if c.kwargs.get("status") == "Synced"]

    @patch("connector.sync.product_sync.frappe")
    def test_strict_push_raises_on_api_error(self, mock_frappe, mock_upsert, *_):
        from connector.sync.product_sync import push_item_strict
        _strict_frappe(mock_frappe, _mock_item())
        client = _client()
        client.create_product.side_effect = MagentoAPIError("down", 503)

        with self.assertRaises(MagentoAPIError):
            push_item_strict("TEST-SKU-001", client)
        self.assertEqual(self._synced_calls(mock_upsert), [])

    @patch("connector.sync.product_sync.frappe")
    def test_strict_push_not_synced_when_global_scope_fails(self, mock_frappe, mock_upsert, mock_log, *_):
        from connector.sync.product_sync import push_item_strict
        _strict_frappe(mock_frappe, _mock_item())
        client = _client()
        client.update_product_global_scope.side_effect = MagentoAPIError("scope", 500)

        with self.assertRaises(MagentoAPIError):
            push_item_strict("TEST-SKU-001", client)
        client.update_product_global_scope.assert_called_once()
        self.assertTrue(client.update_product_global_scope.call_args.kwargs.get("strict"))
        self.assertEqual(self._synced_calls(mock_upsert), [])
        self.assertNotIn("Success", [c.kwargs.get("status") for c in mock_log.call_args_list])

    @patch("connector.sync.product_sync.frappe")
    def test_strict_push_not_synced_when_variant_link_fails(self, mock_frappe, mock_upsert, *_):
        from connector.sync.product_sync import push_item_strict
        _strict_frappe(mock_frappe, _mock_item(variant_of="TEMPLATE-1"))
        client = _client()
        client.get_configurable_children.return_value = []
        client.add_child_to_configurable.side_effect = MagentoAPIError("parent missing", 404)

        with patch("connector.sync.product_sync._get_variant_attributes", return_value=[]):
            with self.assertRaises(MagentoAPIError):
                push_item_strict("TEST-SKU-001", client)
        self.assertEqual(self._synced_calls(mock_upsert), [])

    @patch("connector.sync.product_sync.frappe")
    def test_strict_push_success_marks_synced_after_follow_ups(self, mock_frappe, mock_upsert, mock_log, *_):
        from connector.sync.product_sync import push_item_strict
        _strict_frappe(mock_frappe, _mock_item())
        client = _client()
        order = []
        client.update_product_global_scope.side_effect = lambda *a, **k: order.append("scope")
        mock_upsert.side_effect = lambda *a, **k: order.append("map")

        result = push_item_strict("TEST-SKU-001", client)

        self.assertTrue(result["success"])
        self.assertEqual(order, ["scope", "map"])
        self.assertEqual(mock_log.call_args.kwargs["status"], "Success")

    @patch("connector.sync.product_sync.frappe")
    def test_push_row_for_missing_item_is_dropped(self, mock_frappe, *_):
        from connector.sync.product_sync import push_item_strict
        from connector.sync.queue_worker import TaskNoLongerApplies
        _strict_frappe(mock_frappe, _mock_item())
        mock_frappe.db.exists.return_value = False

        with self.assertRaises(TaskNoLongerApplies):
            push_item_strict("GONE", MagicMock())

    @patch("connector.sync.product_sync.frappe")
    def test_push_row_for_unticked_item_is_dropped(self, mock_frappe, *_):
        from connector.sync.product_sync import push_item_strict
        from connector.sync.queue_worker import TaskNoLongerApplies
        _strict_frappe(mock_frappe, _mock_item(sync_to_magento=0))
        client = MagicMock()

        with self.assertRaises(TaskNoLongerApplies):
            push_item_strict("TEST-SKU-001", client)
        client.get_product.assert_not_called()

    @patch("connector.sync.product_sync.frappe")
    def test_push_defers_when_lock_busy(self, mock_frappe, *_):
        from connector.sync.product_sync import push_item_strict
        from connector.sync.queue_worker import TaskDeferred
        _strict_frappe(mock_frappe, _mock_item())
        mock_frappe.cache.return_value.lock.return_value.acquire.return_value = False

        with self.assertRaises(TaskDeferred):
            push_item_strict("TEST-SKU-001", MagicMock())


class TestSyncSwitchedOff(unittest.TestCase):

    @patch("connector.sync.product_sync._is_sync_enabled", return_value=False)
    @patch("connector.sync.product_sync.frappe")
    def test_strict_push_waits_instead_of_dropping_when_sync_off(self, mock_frappe, _off):
        from connector.sync.product_sync import push_item_strict
        from connector.sync.queue_worker import TaskDeferred
        mock_frappe.cache.return_value.lock.return_value.acquire.return_value = True
        with self.assertRaises(TaskDeferred):
            push_item_strict("TEST-SKU-001", MagicMock())

    @patch("connector.sync.product_sync.require_item_write")
    @patch("connector.sync.product_sync._is_sync_enabled", return_value=False)
    @patch("connector.sync.product_sync.frappe")
    def test_button_says_sync_is_off(self, mock_frappe, _off, _perm):
        from connector.sync.product_sync import push_item_to_magento
        self.assertEqual(
            push_item_to_magento("TEST-SKU-001"),
            {"success": False, "queued": False, "error": "Magento sync is switched off in Magento Settings."},
        )
        mock_frappe.get_doc.assert_not_called()


class TestPushFailureAndButton(unittest.TestCase):

    @patch("connector.sync.product_sync.create_log")
    @patch("connector.sync.product_sync.upsert_map")
    @patch("connector.sync.product_sync.frappe")
    def test_record_push_failure_sets_failed_without_retry_count(self, mock_frappe, mock_upsert, mock_log):
        from connector.sync.product_sync import record_push_failure
        mock_frappe.db.get_value.return_value = 101

        record_push_failure("TEST-SKU-001", MagentoAPIError("bad", 400), {"sku": "x"})

        self.assertEqual(mock_upsert.call_args.kwargs, {"status": "Failed"})
        self.assertEqual(mock_upsert.call_args.args[:2], ("TEST-SKU-001", 101))
        self.assertEqual(mock_log.call_args.kwargs["status"], "Failed")
        item_update = mock_frappe.db.set_value.call_args
        self.assertEqual(item_update.args[:3], ("Item", "TEST-SKU-001", "magento_sync_error"))

    @patch("connector.sync.product_sync.require_item_write")
    @patch("connector.sync.product_sync.enqueue_task")
    @patch("connector.sync.product_sync.push_item_strict")
    @patch("connector.sync.product_sync.frappe")
    def test_button_queues_on_outage(self, mock_frappe, mock_push, mock_enqueue, _perm):
        from connector.sync.product_sync import push_item_to_magento
        mock_push.side_effect = MagentoAPIError("timeout")

        result = push_item_to_magento("TEST-SKU-001")

        self.assertEqual(result["success"], False)
        self.assertEqual(result["queued"], True)
        self.assertEqual(mock_enqueue.call_args.args, ("Product Push", "Item", "TEST-SKU-001"))

    @patch("connector.sync.product_sync.drop_tasks")
    @patch("connector.sync.product_sync.require_item_write")
    @patch("connector.sync.product_sync.push_item_strict", return_value={"success": True})
    @patch("connector.sync.product_sync._is_sync_enabled", return_value=True)
    @patch("connector.sync.product_sync.frappe")
    def test_button_success_clears_the_waiting_row(self, mock_frappe, _on, _push, _perm, mock_drop):
        from connector.sync.product_sync import push_item_to_magento
        self.assertEqual(push_item_to_magento("TEST-SKU-001"), {"success": True})
        mock_drop.assert_called_once_with(["product:TEST-SKU-001"])

    @patch("connector.sync.product_sync.record_push_failure")
    @patch("connector.sync.product_sync.require_item_write")
    @patch("connector.sync.product_sync.enqueue_task")
    @patch("connector.sync.product_sync.push_item_strict")
    @patch("connector.sync.product_sync.frappe")
    def test_button_reports_rejection_without_queueing(self, mock_frappe, mock_push, mock_enqueue, _perm, mock_fail):
        from connector.sync.product_sync import push_item_to_magento
        exc = MagentoAPIError("bad attribute", 400)
        mock_push.side_effect = exc

        result = push_item_to_magento("TEST-SKU-001")

        self.assertEqual(result, {"success": False, "queued": False, "error": "bad attribute"})
        mock_enqueue.assert_not_called()
        mock_fail.assert_called_once()


class TestQueueHooks(unittest.TestCase):

    def _doc(self, **values):
        data = {"item_code": "ITEM-1", "name": "ITEM-1", "disabled": 0, "sync_to_magento": 1,
                "item_group": "Products"}
        data.update(values)
        doc = MagicMock()
        doc.get.side_effect = lambda key, *a, **k: data.get(key)
        return doc

    @patch("connector.sync.product_sync.enqueue_task")
    @patch("connector.sync.product_sync.frappe")
    def test_item_save_adds_push_row(self, mock_frappe, mock_enqueue):
        from connector.sync.product_sync import on_item_save
        mock_frappe.db.get_single_value.return_value = True
        mock_frappe.get_single.return_value = MagicMock(magento_item_groups=[])
        mock_frappe.db.get_value.return_value = 1  # has_variants

        on_item_save(self._doc(), "on_update")

        mock_frappe.enqueue.assert_not_called()
        self.assertEqual(mock_enqueue.call_args.args, ("Product Push", "Item", "ITEM-1"))
        self.assertEqual(mock_enqueue.call_args.kwargs["replace_key"], "product:ITEM-1")
        self.assertTrue(mock_enqueue.call_args.kwargs["is_template"])

    @patch("connector.sync.product_sync.drop_tasks")
    @patch("connector.sync.product_sync.enqueue_task")
    @patch("connector.sync.product_sync.get_magento_product_id", return_value=55)
    @patch("connector.sync.product_sync.frappe")
    def test_item_untick_adds_remove_row(self, mock_frappe, _id, mock_enqueue, mock_drop):
        from connector.sync.product_sync import on_item_save
        mock_frappe.db.get_single_value.return_value = True

        on_item_save(self._doc(sync_to_magento=0), "on_update")

        self.assertEqual(mock_enqueue.call_args.args, ("Product Remove", "Item", "ITEM-1"))
        mock_drop.assert_called_once_with(["stock:ITEM-1"])

    @patch("connector.sync.product_sync.enqueue_task")
    @patch("connector.sync.product_sync.frappe")
    def test_price_change_adds_push_row(self, mock_frappe, mock_enqueue):
        from connector.sync.product_sync import on_item_price_change
        mock_frappe.db.get_single_value.return_value = "Standard Selling"
        mock_frappe.get_single.return_value = MagicMock(magento_item_groups=[])
        mock_frappe.db.get_value.side_effect = [
            {"disabled": 0, "sync_to_magento": 1, "item_group": "Books"},
            0,  # has_variants
        ]
        price = MagicMock()
        price.get.side_effect = lambda k, *a: {"item_code": "ITEM-1", "price_list": "Standard Selling",
                                               "selling": 1}.get(k)

        on_item_price_change(price, "on_update")

        self.assertEqual(mock_enqueue.call_args.args, ("Product Push", "Item", "ITEM-1"))


class TestQueueHandlers(unittest.TestCase):

    def _row(self, task_type, details=None):
        return {"name": "r", "task_type": task_type, "reference_doctype": "Item",
                "reference_name": "ITEM-1", "details": details or {}}

    @patch("connector.sync.product_sync.remove_from_magento")
    @patch("connector.sync.product_sync.is_item_eligible_for_magento", return_value=True)
    @patch("connector.sync.product_sync.frappe")
    def test_remove_row_dropped_when_item_ticked_again(self, mock_frappe, _elig, mock_remove):
        from connector.sync.product_sync import _send_product_remove
        from connector.sync.queue_worker import TaskNoLongerApplies
        mock_frappe.db.get_value.return_value = {"disabled": 0, "sync_to_magento": 1, "item_group": "Books"}

        with self.assertRaises(TaskNoLongerApplies):
            _send_product_remove(self._row("Product Remove"), MagicMock())
        mock_remove.assert_not_called()

    @patch("connector.sync.product_sync.remove_from_magento")
    @patch("connector.sync.product_sync.frappe")
    def test_remove_row_for_deleted_item_removes_with_snapshot(self, mock_frappe, mock_remove):
        from connector.sync.product_sync import _send_product_remove
        mock_frappe.db.get_value.return_value = None

        _send_product_remove(self._row("Product Remove", {"magento_product_id": 55, "magento_sku": "S"}), MagicMock())

        mock_remove.assert_called_once_with("ITEM-1", 55, "S", strict=True)

    def test_handlers_registered(self):
        import connector.sync.product_sync  # noqa: F401
        from connector.sync.queue_worker import HANDLERS
        for task_type in ("Product Push", "Product Disable", "Product Remove"):
            self.assertIn(task_type, HANDLERS)
        self.assertIsNotNone(HANDLERS["Product Push"].on_rejected)


class TestStrictRemoveAndDisable(unittest.TestCase):

    @patch("connector.sync.product_sync.delete_map")
    @patch("connector.sync.product_sync.create_log")
    @patch("connector.sync.product_sync.get_magento_product_id", return_value=55)
    @patch("connector.sync.product_sync.MagentoClient")
    @patch("connector.sync.product_sync.frappe")
    def test_remove_strict_raises_and_keeps_map_on_outage(self, mock_frappe, mock_client_cls, _id, mock_log, mock_delete_map):
        from connector.sync.product_sync import remove_from_magento
        mock_frappe.db.get_value.return_value = {"magento_product_id": 55, "magento_sku": "S"}
        client = mock_client_cls.return_value
        client.delete_product.side_effect = MagentoAPIError("timeout")
        client.update_product.side_effect = MagentoAPIError("timeout")

        with self.assertRaises(MagentoAPIError) as ctx:
            remove_from_magento("ITEM-1", strict=True)
        self.assertEqual(str(ctx.exception), "timeout")
        mock_delete_map.assert_not_called()
        mock_log.assert_not_called()

    @patch("connector.sync.product_sync.delete_map")
    @patch("connector.sync.product_sync.create_log")
    @patch("connector.sync.product_sync.get_magento_product_id", return_value=55)
    @patch("connector.sync.product_sync.MagentoClient")
    @patch("connector.sync.product_sync.frappe")
    def test_remove_strict_hides_product_when_delete_is_refused_with_5xx(self, mock_frappe, mock_client_cls, _id, mock_log, mock_delete_map):
        """A deleted Item's product must not stay sellable while the removal is retried."""
        from connector.sync.product_sync import remove_from_magento
        mock_frappe.db.get_value.return_value = {"magento_product_id": 55, "magento_sku": "S"}
        client = mock_client_cls.return_value
        client.delete_product.side_effect = MagentoAPIError("server error", 503)

        with self.assertRaises(MagentoAPIError):
            remove_from_magento("ITEM-1", strict=True)
        client.update_product.assert_called_once_with("S", {"status": 2})
        mock_delete_map.assert_not_called()

    @patch("connector.sync.product_sync.delete_map")
    @patch("connector.sync.product_sync.create_log")
    @patch("connector.sync.product_sync.get_magento_product_id", return_value=55)
    @patch("connector.sync.product_sync.MagentoClient")
    @patch("connector.sync.product_sync.frappe")
    def test_remove_strict_succeeds_when_delete_refused_but_disable_works(self, mock_frappe, mock_client_cls, _id, mock_log, mock_delete_map):
        from connector.sync.product_sync import remove_from_magento
        mock_frappe.db.get_value.return_value = {"magento_product_id": 55, "magento_sku": "S"}
        mock_frappe.db.exists.return_value = True
        client = mock_client_cls.return_value
        client.delete_product.side_effect = MagentoAPIError("cannot delete", 400)

        remove_from_magento("ITEM-1", strict=True)

        client.update_product.assert_called_once_with("S", {"status": 2})
        mock_delete_map.assert_called_once_with("ITEM-1")
        self.assertEqual(mock_log.call_args.kwargs["status"], "Success")

    @patch("connector.sync.product_sync.delete_map")
    @patch("connector.sync.product_sync.create_log")
    @patch("connector.sync.product_sync.get_magento_product_id", return_value=55)
    @patch("connector.sync.product_sync.MagentoClient")
    @patch("connector.sync.product_sync.frappe")
    def test_remove_strict_raises_when_delete_and_disable_refused(self, mock_frappe, mock_client_cls, _id, mock_log, mock_delete_map):
        from connector.sync.product_sync import remove_from_magento
        mock_frappe.db.get_value.return_value = {"magento_product_id": 55, "magento_sku": "S"}
        client = mock_client_cls.return_value
        client.delete_product.side_effect = MagentoAPIError("cannot delete", 400)
        client.update_product.side_effect = MagentoAPIError("cannot disable", 400)

        with self.assertRaises(MagentoAPIError):
            remove_from_magento("ITEM-1", strict=True)
        mock_delete_map.assert_not_called()

    @patch("connector.sync.product_sync.delete_map")
    @patch("connector.sync.product_sync.create_log")
    @patch("connector.sync.product_sync.get_magento_product_id", return_value=101)
    @patch("connector.sync.product_sync.MagentoClient")
    @patch("connector.sync.product_sync.frappe")
    def test_disable_strict_raises_on_failure(self, mock_frappe, mock_client_cls, _id, mock_log, mock_delete_map):
        from connector.sync.product_sync import disable_in_magento
        mock_frappe.db.get_single_value.return_value = True
        mock_frappe.db.exists.return_value = True
        mock_frappe.db.get_value.side_effect = [1, {"magento_product_id": 101, "magento_sku": "S"}]
        client = mock_client_cls.return_value
        client.delete_product.side_effect = MagentoAPIError("boom", 500)

        with self.assertRaises(MagentoAPIError):
            disable_in_magento("ITEM-1", strict=True)
        client.update_product.assert_called_once_with("S", {"status": 2})
        mock_delete_map.assert_not_called()

    @patch("connector.sync.product_sync.frappe")
    def test_disable_strict_drops_row_for_reenabled_item(self, mock_frappe):
        from connector.sync.product_sync import disable_in_magento
        from connector.sync.queue_worker import TaskNoLongerApplies
        mock_frappe.db.get_single_value.return_value = True
        mock_frappe.db.exists.return_value = True
        mock_frappe.db.get_value.return_value = 0

        with self.assertRaises(TaskNoLongerApplies):
            disable_in_magento("ITEM-1", strict=True)


class TestScheduledSeeding(unittest.TestCase):

    @patch("connector.sync.product_sync.kick_worker")
    @patch("connector.sync.product_sync.enqueue_scheduled_bulk", return_value=2)
    @patch("connector.sync.product_sync._get_items_needing_full_sync", return_value=["TPL", "VAR"])
    @patch("connector.sync.product_sync.frappe")
    def test_full_sync_seeds_rows_and_kicks_worker(self, mock_frappe, _needing, mock_bulk, mock_kick):
        from connector.sync.product_sync import full_product_sync
        mock_frappe.db.get_single_value.return_value = True
        mock_frappe.get_all.return_value = ["TPL"]  # templates among them

        with patch("connector.sync.product_sync._is_sync_enabled", return_value=True):
            full_product_sync()

        self.assertEqual(mock_bulk.call_args.args[:2], ("Product Push", "Item"))
        self.assertEqual(mock_bulk.call_args.args[2], [
            ("TPL", "product:TPL", True),
            ("VAR", "product:VAR", False),
        ])
        mock_kick.assert_called_once()

    @patch("connector.sync.product_sync.kick_worker")
    @patch("connector.sync.product_sync.enqueue_scheduled_bulk", return_value=1)
    @patch("connector.sync.product_sync.frappe")
    def test_cleanup_disabled_seeds_disable_rows(self, mock_frappe, mock_bulk, mock_kick):
        from connector.sync.product_sync import cleanup_disabled_items_from_magento
        mock_frappe.db.get_single_value.return_value = True
        mock_frappe.db.sql.return_value = [{"item_code": "OLD-1"}]

        with patch("connector.sync.product_sync._is_magento_enabled", return_value=True):
            cleanup_disabled_items_from_magento()

        self.assertEqual(mock_bulk.call_args.args, ("Product Disable", "Item", [("OLD-1", "product:OLD-1", False)]))
        mock_frappe.enqueue.assert_not_called()
        mock_kick.assert_called_once()

    def test_removed_scheduling_code_is_gone(self):
        import connector.sync.product_sync as ps
        for name in ("retry_failed_product_sync", "is_full_product_sync_running", "_rotate_from_cursor",
                     "_handle_push_failure", "_backoff_minutes", "MAX_RETRIES", "_enqueue_product_job"):
            self.assertFalse(hasattr(ps, name), name)


class TestLegacyJobTargets(unittest.TestCase):
    """RQ jobs queued before the deploy still name the old functions; they must queue rows, not fail."""

    @patch("connector.sync.product_sync._enqueue_product_sync")
    def test_old_single_push_job_queues_a_push(self, mock_enqueue):
        from connector.sync.product_sync import _push_item_to_magento
        _push_item_to_magento("ITEM-1")
        mock_enqueue.assert_called_once_with("ITEM-1", mode="push")

    @patch("connector.sync.product_sync._enqueue_product_sync")
    def test_old_batch_jobs_queue_rows(self, mock_enqueue):
        from connector.sync.product_sync import _run_batch_disabled_cleanup, _run_batch_product_sync
        _run_batch_product_sync(["A", "B"], time_budget_seconds=780)
        _run_batch_disabled_cleanup(["C"])
        self.assertEqual(
            [(c.args, c.kwargs) for c in mock_enqueue.call_args_list],
            [(("A",), {"mode": "push"}), (("B",), {"mode": "push"}), (("C",), {"mode": "disable"})],
        )

    @patch("connector.sync.product_sync.full_product_sync")
    def test_old_chunk_job_runs_the_catch_up(self, mock_full):
        from connector.sync.product_sync import run_full_product_sync_chunk
        run_full_product_sync_chunk(chunk_no=3)
        mock_full.assert_called_once_with()

    def test_old_scheduler_task_is_a_no_op(self):
        from connector.tasks import retry_failed_product_sync
        self.assertIsNone(retry_failed_product_sync())


if __name__ == "__main__":
    unittest.main()
