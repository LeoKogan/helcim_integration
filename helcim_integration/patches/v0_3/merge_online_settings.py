"""Move Helcim Online Settings into Helcim Settings, and clear false "unknown charge" flags."""

import frappe
from frappe.utils.password import get_decrypted_password, remove_encrypted_password

OLD = "Helcim Online Settings"
NEW = "Helcim Settings"


def execute():
	move_settings()
	clear_online_orphans()


def move_settings():
	# The old DocType's files are gone, so read the stored values directly.
	old = frappe.db.get_singles_dict(OLD)
	if old:
		# Also write a 0, so other apps can tell "turned off" from "never set up".
		frappe.db.set_single_value(NEW, "online_enabled", 1 if str(old.get("enabled")) == "1" else 0)
		if not _move_token():
			return
	# The gateway must stop pointing at the old page before that page is deleted.
	from helcim_integration.gateway import register_helcim_gateway

	register_helcim_gateway()
	frappe.delete_doc("DocType", OLD, force=True, ignore_missing=True)
	frappe.db.delete("Singles", {"doctype": OLD})


def _move_token() -> bool:
	"""Copy the token, unless the register's token is the same one. False keeps the old page's data."""
	try:
		token = get_decrypted_password(OLD, OLD, "api_token", raise_exception=False)
	except Exception:
		print("Helcim: the online API token could not be read. Enter it again in Helcim Settings.")
		return False
	if token:
		settings = frappe.get_single(NEW)
		shared = settings.get_password("api_token", raise_exception=False)
		# In Test Mode the shared token is the test one, so a live shop keeps its own.
		if settings.test_mode or token != shared:
			from frappe.utils.password import set_encrypted_password

			set_encrypted_password(NEW, NEW, token, "online_api_token")
			frappe.db.set_single_value(NEW, "online_api_token", "*" * len(token))
		remove_encrypted_password(OLD, OLD, "api_token")
	return True


def clear_online_orphans():
	from helcim_integration.api.online import clear_orphan_flag

	for row in frappe.get_all(
		"Helcim Online Checkout",
		filters={"status": "Completed", "transaction_id": ["is", "set"]},
		fields=["payment_request", "transaction_id"],
		limit=0,
	):
		clear_orphan_flag(row.transaction_id, row.payment_request)
