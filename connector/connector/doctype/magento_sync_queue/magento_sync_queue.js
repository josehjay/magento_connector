// Magento Sync Queue form: one waiting change. Retry it now, or discard it.

frappe.ui.form.on("Magento Sync Queue", {
    refresh(frm) {
        if (frm.is_new()) return;

        frm.disable_save();

        if (frm.doc.status === "Needs Attention") {
            frm.set_intro(
                __("Magento refused this change. Fix the cause, then press Retry, or Discard it."),
                "red"
            );
        } else if (frm.doc.status === "On Hold") {
            frm.set_intro(
                __("Magento was unreachable for longer than the automatic retry window. Press Retry or use Sync now on the list once Magento is back."),
                "orange"
            );
        }

        frm.add_custom_button(__("Retry"), function () {
            frappe.call({
                method: "connector.sync.queue_actions.retry_rows",
                args: { names: [frm.doc.name] },
                callback: function () {
                    frappe.show_alert({ message: __("This change will be sent again."), indicator: "green" });
                    frm.reload_doc();
                },
            });
        });

        frm.add_custom_button(__("Discard"), function () {
            var is_order = (frm.doc.task_type || "").indexOf("Order") === 0;
            var message = is_order
                ? __("Discard this order update? It will not be sent to Magento.")
                : __("Discard this change? It comes back at the next catch-up if the item still differs from Magento.");
            frappe.confirm(message, function () {
                frappe.call({
                    method: "connector.sync.queue_actions.discard_rows",
                    args: { names: [frm.doc.name] },
                    callback: function () {
                        frappe.set_route("List", "Magento Sync Queue");
                    },
                });
            });
        });
    },
});
