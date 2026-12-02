// Magento Sync Queue list: changes waiting to be sent to Magento.
// Sync now (check Magento, then send everything waiting), and bulk Retry / Discard.

(function () {
    "use strict";

    var INDICATORS = {
        "Queued": "blue",
        "Retrying": "orange",
        "On Hold": "red",
        "Needs Attention": "red",
    };

    function selected_names(listview) {
        return (listview.get_checked_items() || []).map(function (row) { return row.name; });
    }

    function run_sync_now(listview) {
        frappe.call({
            method: "connector.sync.queue_actions.sync_now",
            freeze: true,
            freeze_message: __("Checking Magento…"),
            callback: function (r) {
                var res = r.message || {};
                if (res.ok) {
                    frappe.show_alert({
                        message: __("{0} changes are being sent.", [res.reset || 0]),
                        indicator: "green",
                    });
                    listview.refresh();
                } else {
                    frappe.msgprint({
                        title: __("Sync now"),
                        message: frappe.utils.escape_html(res.message || __("Magento is still unreachable.")),
                        indicator: "red",
                    });
                }
            },
        });
    }

    function retry_selected(listview) {
        var names = selected_names(listview);
        if (!names.length) return;
        frappe.call({
            method: "connector.sync.queue_actions.retry_rows",
            args: { names: names },
            callback: function (r) {
                var res = r.message || {};
                frappe.show_alert({
                    message: __("{0} changes will be sent again.", [res.reset || 0]),
                    indicator: "green",
                });
                listview.clear_checked_items();
                listview.refresh();
            },
        });
    }

    function discard_selected(listview) {
        var names = selected_names(listview);
        if (!names.length) return;
        frappe.confirm(
            __("Discard {0} selected changes? Order updates are discarded for good. Product, stock and attribute changes come back at the next catch-up if the item still differs from Magento.", [names.length]),
            function () {
                frappe.call({
                    method: "connector.sync.queue_actions.discard_rows",
                    args: { names: names },
                    callback: function (r) {
                        var res = r.message || {};
                        frappe.show_alert({
                            message: __("{0} changes discarded.", [res.discarded || 0]),
                            indicator: "orange",
                        });
                        listview.clear_checked_items();
                        listview.refresh();
                    },
                });
            }
        );
    }

    frappe.listview_settings["Magento Sync Queue"] = {
        hide_name_column: true,
        add_fields: ["status", "task_type", "attempts", "next_try_at"],

        get_indicator: function (doc) {
            var color = INDICATORS[doc.status] || "gray";
            return [__(doc.status), color, "status,=," + doc.status];
        },

        onload: function (listview) {
            listview.page.set_primary_action(__("Sync now"), function () {
                run_sync_now(listview);
            }, "refresh");

            listview.page.add_action_item(__("Retry"), function () {
                retry_selected(listview);
            });
            listview.page.add_action_item(__("Discard"), function () {
                discard_selected(listview);
            });
        },
    };
})();
