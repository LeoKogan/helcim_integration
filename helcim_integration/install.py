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
	],
	"Payment Request": [
		{
			"fieldname": "helcim_transaction_id",
			"label": "Helcim Transaction ID",
			"fieldtype": "Data",
			"insert_after": "payment_url",
			"read_only": 1,
			"no_copy": 1,
			"description": "HelcimPay.js transactionId for an online card payment.",
		}
	],
	"Payment Entry": [
		{
			"fieldname": "helcim_transaction_id",
			"label": "Helcim Transaction ID",
			"fieldtype": "Data",
			"insert_after": "reference_no",
			"read_only": 1,
			"no_copy": 1,
			"description": "HelcimPay.js transactionId for an online card payment.",
		}
	],
}


def ensure_custom_fields() -> None:
	fields_to_create = {}
	for doctype, fields in CUSTOM_FIELDS.items():
		if doctype == "Sales Invoice Payment" or frappe.db.exists("DocType", doctype):
			fields_to_create[doctype] = fields
	if fields_to_create:
		create_custom_fields(fields_to_create, ignore_validate=True)
	for doctype, fields in fields_to_create.items():
		for field in fields:
			name = f"{doctype}-{field['fieldname']}"
			if frappe.db.exists("Custom Field", name):
				frappe.db.set_value("Custom Field", name, "module", "Helcim Integration")


def after_install() -> None:
	from helcim_integration.gateway import register_helcim_gateway
	from helcim_integration.pos_profiles import add_to_all_profiles

	ensure_custom_fields()
	add_to_all_profiles()
	register_helcim_gateway()


def after_migrate() -> None:
	from helcim_integration.gateway import register_helcim_gateway

	ensure_custom_fields()
	register_helcim_gateway()
