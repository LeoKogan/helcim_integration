"""Register Payment Gateway ``Helcim`` without importing DocType controllers.

Unit tests install a Frappe stand-in that is not a package, so gateway
registration cannot live next to ``from frappe.model.document import Document``.
"""

from __future__ import annotations

import frappe

GATEWAY_NAME = "Helcim"
SETTINGS_DOCTYPE = "Helcim Online Settings"


def register_helcim_gateway() -> None:
	"""Create Payment Gateway ``Helcim`` pointing at Helcim Online Settings.

	``payments.utils.get_checkout_url`` loads ``{gateway} Settings``. This app
	already has POS ``Helcim Settings``, so the Payment Gateway row stores
	``gateway_settings`` / ``gateway_controller``. Payment Request uses that
	controller. ``Helcim Settings.get_payment_url`` delegates to the online
	settings so the legacy checkout URL helper still works.
	"""
	if not frappe.db.exists("DocType", "Payment Gateway"):
		return
	values = {
		"gateway_settings": SETTINGS_DOCTYPE,
		"gateway_controller": SETTINGS_DOCTYPE,
	}
	if frappe.db.exists("Payment Gateway", GATEWAY_NAME):
		frappe.db.set_value("Payment Gateway", GATEWAY_NAME, values)
		return
	try:
		from payments.utils import create_payment_gateway

		create_payment_gateway(
			GATEWAY_NAME,
			settings=SETTINGS_DOCTYPE,
			controller=SETTINGS_DOCTYPE,
		)
	except Exception:
		frappe.get_doc(
			{
				"doctype": "Payment Gateway",
				"gateway": GATEWAY_NAME,
				**values,
			}
		).insert(ignore_permissions=True)
