from frappe.model.document import Document


class MagentoSyncQueue(Document):
    """One change waiting to be sent to Magento. See connector/sync/sync_queue.py."""
