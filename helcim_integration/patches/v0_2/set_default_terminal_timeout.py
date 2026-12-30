"""Change the old default card-terminal wait to 30 seconds."""

import frappe


def execute():
	# Read the stored value directly; loading the document can fill in defaults.
	settings = frappe.db.get_singles_dict("Helcim Settings")
	value = settings.get("timeout_seconds")
	text = "" if value is None else str(value).strip()
	if text in ("", "0", "120"):
		frappe.db.set_single_value("Helcim Settings", "timeout_seconds", 30)
	# Other values are custom timeouts chosen by the site administrator.
