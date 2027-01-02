"""Single settings document for the register and the online shop.

Tokens stay in Password fields and are not logged.
"""

from urllib.parse import urlencode

import frappe
from frappe.model.document import Document

from helcim_integration.api.signature import WEBHOOK_PATH, path_contains_forbidden_word
from helcim_integration.gateway import register_helcim_gateway


class HelcimSettings(Document):
	def validate(self):
		# The public path is fixed so a user cannot save a URL Helcim will reject.
		self.webhook_path = WEBHOOK_PATH
		if path_contains_forbidden_word(self.webhook_path):
			frappe.throw("The Helcim webhook path must not contain the word Helcim.")
		self.webhook_url = frappe.utils.get_url(self.webhook_path)
		self.checkout_url = frappe.utils.get_url("/helcim_checkout")
		if int(self.timeout_seconds or 0) <= 0:
			self.timeout_seconds = 30
		if int(self.http_timeout_seconds or 0) <= 0:
			self.http_timeout_seconds = 30
		self.currency = (self.currency or "CAD").upper()

	def on_update(self):
		register_helcim_gateway()

	def validate_transaction_currency(self, currency):
		"""Called by Payment Request before it offers this gateway."""
		configured = (self.currency or "CAD").upper()
		if (currency or "").upper() != configured:
			frappe.throw(
				f"Please select another payment method. Helcim online payments use currency '{configured}'."
			)

	def get_payment_url(self, **kwargs):
		"""Called by Payment Request for the address the customer pays at."""
		reference = kwargs.get("reference_docname") or kwargs.get("order_id") or ""
		query = urlencode({"payment_request": reference})
		return frappe.utils.get_url(f"/helcim_checkout?{query}")
