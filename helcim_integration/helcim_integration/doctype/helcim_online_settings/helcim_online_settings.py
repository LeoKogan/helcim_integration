"""Online HelcimPay.js settings. The API token stays in a Password field."""

from __future__ import annotations

from urllib.parse import urlencode

import frappe
from frappe.model.document import Document
from frappe.utils import get_url

from helcim_integration.gateway import register_helcim_gateway


class HelcimOnlineSettings(Document):
	def validate(self):
		self.currency = (self.currency or "CAD").upper()
		if self.currency != "CAD":
			frappe.throw("Helcim online payments for this store use CAD.")
		self.checkout_url = get_url("/helcim_checkout")

	def on_update(self):
		register_helcim_gateway()

	def validate_transaction_currency(self, currency):
		wanted = (currency or "").upper()
		configured = (self.currency or "CAD").upper()
		if wanted != configured:
			frappe.throw(
				f"Please select another payment method. Helcim online payments use currency '{configured}'."
			)

	def get_payment_url(self, **kwargs):
		reference = kwargs.get("reference_docname") or kwargs.get("order_id") or ""
		query = urlencode({"payment_request": reference})
		return get_url(f"/helcim_checkout?{query}")
