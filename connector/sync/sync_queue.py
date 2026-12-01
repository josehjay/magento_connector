"""
Magento Sync Queue: every change the connector sends to Magento waits here
as one row until Magento accepts it.

Design: docs/superpowers/specs/2026-12-01-magento-sync-queue-design.md
"""

QUEUE = "Magento Sync Queue"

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
