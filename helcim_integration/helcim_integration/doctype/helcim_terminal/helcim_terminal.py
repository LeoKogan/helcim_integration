"""One physical Helcim reader. Adding a till is a new row, not a code change."""

import frappe
from frappe.model.document import Document

from helcim_integration.api.client import HelcimError, validate_device_code


class HelcimTerminal(Document):
	def validate(self):
		try:
			self.device_code = validate_device_code(self.device_code)
		except HelcimError as exc:
			frappe.throw(str(exc))
		if not self.is_default:
			return
		others = frappe.get_all(
			"Helcim Terminal",
			filters={"pos_profile": self.pos_profile, "is_default": 1, "name": ["!=", self.name or ""]},
			limit=1,
		)
		if others:
			frappe.throw("This POS Profile already has a default Helcim terminal.")
