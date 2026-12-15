frappe.provide("ksa_compliance");

ksa_compliance.set_site_move = function (names, start, callback) {
    const run = () => frappe.call({
        freeze: true,
        method: "ksa_compliance.ksa_compliance.doctype.zatca_business_settings.zatca_business_settings.set_site_move",
        args: {names, start: start ? 1 : 0},
        callback,
    });
    if (!start) return run();
    frappe.confirm(__(
        "The private key will be stored encrypted in the database until you click Finish Site Move. " +
        "The new bench must use the same encryption_key in site_config.json. " +
        "A backup taken in the meantime contains the private key: delete it."
    ), run);
};
