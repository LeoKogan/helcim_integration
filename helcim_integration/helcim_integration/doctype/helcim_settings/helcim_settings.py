"""Single settings document. Tokens stay in Password fields and are not logged."""

import frappe
from frappe.model.document import Document

from helcim_integration.api.signature import WEBHOOK_PATH, path_contains_forbidden_word


class HelcimSettings(Document):
	def validate(self):
		# The public path is fixed so a user cannot save a URL Helcim will reject.
		self.webhook_path = WEBHOOK_PATH
		if path_contains_forbidden_word(self.webhook_path):
			frappe.throw("The Helcim webhook path must not contain the word Helcim.")
		self.webhook_url = frappe.utils.get_url(self.webhook_path)
		if int(self.timeout_seconds or 0) <= 0:
			self.timeout_seconds = 30
		if int(self.http_timeout_seconds or 0) <= 0:
			self.http_timeout_seconds = 30
		self.currency = (self.currency or "CAD").upper()

	def validate_transaction_currency(self, currency):
		# payments.utils.get_checkout_url loads "{gateway} Settings". The online
		# gateway is named Helcim, so that helper lands here. Delegate.
		return frappe.get_single("Helcim Online Settings").validate_transaction_currency(currency)

	def get_payment_url(self, **kwargs):
		return frappe.get_single("Helcim Online Settings").get_payment_url(**kwargs)
