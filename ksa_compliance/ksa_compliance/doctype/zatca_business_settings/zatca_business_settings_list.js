frappe.listview_settings["ZATCA Business Settings"] = {
    onload: function (listview) {
        for (const [label, start] of [[__("Prepare for Site Move"), true], [__("Finish Site Move"), false]]) {
            listview.page.add_action_item(label, () =>
                ksa_compliance.set_site_move(listview.get_checked_items(true), start, () => listview.refresh()));
        }
    },
};
