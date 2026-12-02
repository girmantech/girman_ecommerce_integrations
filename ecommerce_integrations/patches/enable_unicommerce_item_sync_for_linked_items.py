import frappe

from ecommerce_integrations.unicommerce.constants import ITEM_SYNC_CHECKBOX, MODULE_NAME


def execute():
	"""Inventory sync now skips items with "Sync Item with Unicommerce" unchecked.

	Enable it on every item already linked with Unicommerce, so their stock keeps syncing.
	"""
	if not frappe.db.has_column("Item", ITEM_SYNC_CHECKBOX):
		return

	Item = frappe.qb.DocType("Item")
	EcommerceItem = frappe.qb.DocType("Ecommerce Item")
	linked_items = (
		frappe.qb.from_(EcommerceItem)
		.select(EcommerceItem.erpnext_item_code)
		.where(EcommerceItem.integration == MODULE_NAME)
	)

	(
		frappe.qb.update(Item)
		.set(Item[ITEM_SYNC_CHECKBOX], 1)
		.where(Item.name.isin(linked_items))
		.run()
	)
