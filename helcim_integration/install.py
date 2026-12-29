"""Install helpers. Custom fields are also shipped as fixtures."""

from __future__ import annotations

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

# reference_no already exists on Sales Invoice Payment and stores the Helcim
# transaction id. These fields only add the audit link and the card type.
CUSTOM_FIELDS = {
	"Sales Invoice Payment": [
		{
			"fieldname": "helcim_transaction",
			"label": "Helcim Transaction",
			"fieldtype": "Link",
			"options": "Helcim Transaction",
			"insert_after": "reference_no",
			"read_only": 1,
			"no_copy": 1,
			"description": "Approved Helcim attempt that backs this payment row.",
		},
		{
			"fieldname": "helcim_card_type",
			"label": "Helcim Card Type",
			"fieldtype": "Data",
			"insert_after": "helcim_transaction",
			"read_only": 1,
			"no_copy": 1,
			"description": "DB means Interac debit and must be refunded on the reader.",
		},
	]
}


def ensure_custom_fields() -> None:
	create_custom_fields(CUSTOM_FIELDS, ignore_validate=True)
	for field in CUSTOM_FIELDS["Sales Invoice Payment"]:
		name = f"Sales Invoice Payment-{field['fieldname']}"
		if frappe.db.exists("Custom Field", name):
			frappe.db.set_value("Custom Field", name, "module", "Helcim Integration")


def after_install() -> None:
	from helcim_integration.pos_profiles import add_to_all_profiles

	ensure_custom_fields()
	add_to_all_profiles()


def after_migrate() -> None:
	ensure_custom_fields()
