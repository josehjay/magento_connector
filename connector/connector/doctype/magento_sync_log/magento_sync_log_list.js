// Magento Sync Log list: select failed logs, then Actions → Resync puts the
// change behind each one back into the Magento Sync Queue.

frappe.listview_settings["Magento Sync Log"] = {
    get_indicator: function (doc) {
        var colors = { "Success": "green", "Failed": "red", "Skipped": "gray" };
        return [__(doc.status), colors[doc.status] || "gray", "status,=," + doc.status];
    },

    onload: function (listview) {
        listview.page.add_action_item(__("Resync"), function () {
            var names = (listview.get_checked_items() || []).map(function (row) { return row.name; });
            if (!names.length) return;

            frappe.confirm(
                __("Resync {0} selected logs? Each failed change is sent to Magento again through the Sync Queue, using the current data in ERPNext.", [names.length]),
                function () {
                    frappe.call({
                        method: "connector.sync.queue_actions.resync_from_logs",
                        args: { names: names },
                        freeze: true,
                        freeze_message: __("Queuing changes…"),
                        callback: function (r) {
                            var res = r.message || {};
                            var esc = frappe.utils.escape_html;
                            var html = "<p>" + esc(__("{0} changes queued.", [res.queued || 0])) +
                                ' <a href="/app/magento-sync-queue">' + esc(__("Open the queue")) + "</a></p>";
                            var skipped = res.skipped || [];
                            if (skipped.length) {
                                html += "<p>" + esc(__("{0} logs skipped:", [skipped.length])) + "</p><ul>" +
                                    skipped.map(function (s) {
                                        return "<li><b>" + esc(s.log) + "</b>" +
                                            (s.document ? " (" + esc(s.document) + ")" : "") +
                                            " — " + esc(s.reason) + "</li>";
                                    }).join("") + "</ul>";
                            }
                            frappe.msgprint({
                                title: __("Resync"),
                                message: html,
                                indicator: skipped.length && !res.queued ? "orange" : "green",
                            });
                            listview.clear_checked_items();
                        },
                    });
                }
            );
        });
    },
};
