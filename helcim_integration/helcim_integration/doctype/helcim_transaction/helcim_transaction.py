"""Append-only audit of each Helcim attempt. Status changes are tracked, not deleted."""

import frappe
from frappe.model.document import Document

from helcim_integration.api.state import sanitize_card_number


class HelcimTransaction(Document):
	def validate(self):
		if self.card_number_masked:
			self.card_number_masked = sanitize_card_number(self.card_number_masked)
		self._reject_duplicate("transaction_id")
		self._reject_duplicate("webhook_id")

	def _reject_duplicate(self, fieldname):
		value = self.get(fieldname)
		if not value:
			return
		existing = frappe.db.exists(
			"Helcim Transaction",
			{fieldname: value, "name": ["!=", self.name or ""]},
		)
		if existing:
			frappe.throw(f"Another Helcim Transaction already uses this {fieldname}.")
