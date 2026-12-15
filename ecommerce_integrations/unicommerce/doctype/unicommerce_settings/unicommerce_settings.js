// Copyright (c) 2021, Frappe and contributors
// For license information, please see LICENSE

frappe.ui.form.on("Unicommerce Settings", {
	refresh(frm) {
		if (!frm.doc.enable_unicommerce) {
			return;
		}

		frm.add_custom_button(__("View Logs"), () => {
			frappe.set_route("List", "Ecommerce Integration Log", {
				integration: "Unicommerce",
			});
		});

		let sync_buttons = ["Items", "Orders", "Inventory"];

		sync_buttons.forEach((action) => {
			frm.add_custom_button(
				action,
				() => {
					frappe.call({
						method: "ecommerce_integrations.unicommerce.utils.force_sync",
						args: {
							document: action,
						},
						callback: (r) => {
							if (!r.exc) {
								frappe.msgprint(__(`Intiated ${action} Sync.`));
							}
						},
					});
				},
				__("Sync Now"),
			);
		});

		frm.add_custom_button(
			__("Inventory (Full Resync)"),
			() => {
				frappe.prompt(
					[
						{
							fieldname: "warehouse",
							fieldtype: "Link",
							options: "Warehouse",
							label: __("Warehouse"),
							description: __("Leave empty to resend all warehouses."),
						},
					],
					({ warehouse }) => {
						frappe.call({
							method: "ecommerce_integrations.unicommerce.inventory.resend_all_inventory",
							args: { warehouse },
							freeze: true,
							freeze_message: __("Preparing full inventory resync..."),
							callback: (r) => {
								if (!r.exc) {
									frappe.msgprint(
										__("Full resync started for {0} items. Check View Logs for the summary.", [
											r.message,
										]),
									);
								}
							},
						});
					},
					__("Full Inventory Resync"),
					__("Resend"),
				);
			},
			__("Sync Now"),
		);

		frm.add_custom_button(
			__("Return Putaways"),
			() => {
				frappe.call({
					method: "ecommerce_integrations.unicommerce.return_putaway.sync_completed_returns",
					args: { force: true },
					freeze: true,
					freeze_message: __("Syncing return putaways..."),
					callback: (r) => {
						if (!r.exc) {
							frappe.msgprint(
								__("Return putaway sync completed. Check View Logs for the summary."),
							);
						}
					},
				});
			},
			__("Sync Now"),
		);

		frm.add_custom_button(__("Test sync_new_orders"), () => {
			frappe.call({
				method: "ecommerce_integrations.unicommerce.order.sync_new_orders",
				args: { force: true },
				freeze: true,
				freeze_message: "Running sync_new_orders...",
				callback: (r) => {
					frappe.msgprint("Done! Check VS Code debugger.");
					console.log(r);
				},
			});
		}, __("Debug"));

		frm.add_custom_button(__("Test prepare_delivery_note"), () => {
			frappe.call({
				method: "ecommerce_integrations.unicommerce.delivery_note.prepare_delivery_note",
				args: { force: 1 },
				freeze: true,
				freeze_message: "Running prepare_delivery_note...",
				callback: (r) => {
					frappe.msgprint("Done! Check logs.");
					console.log(r);
				},
			});
		}, __("Debug"));

		frm.add_custom_button(__("Test sync_completed_returns"), () => {
			frappe.call({
				method: "ecommerce_integrations.unicommerce.return_putaway.sync_completed_returns",
				args: { force: true },
				freeze: true,
				freeze_message: "Running sync_completed_returns...",
				callback: (r) => {
					frappe.msgprint("Done! Check logs.");
					console.log(r);
				},
			});
		}, __("Debug"));
	},

	onload: function (frm) {
		// naming series options
		frappe.call({
			method: "ecommerce_integrations.utils.naming_series.get_series",
			callback: function (r) {
				$.each(r.message, (key, value) => {
					set_field_options(key, value);
				});
			},
		});

		frm.fields_dict["warehouse_mapping"].grid.get_field(
			"erpnext_warehouse",
		).get_query = function (doc) {
			return {
				filters: {
					disabled: 0,
				},
			};
		};
	},
});