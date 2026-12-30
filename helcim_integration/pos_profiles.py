"""Offer the Helcim payment method on every POS Profile. Standard ERPNext only.

It runs once on install, or on the first migrate of a site that has the app already, and
for each POS Profile created later. A method that a person removes from a profile stays
removed. It is never the default method, and it takes no payment until Helcim is set up:
see ``not_set_up_message`` and events.py.
"""

from __future__ import annotations

import frappe

DEFAULT_MODE = "Helcim Card"
CARD_MODE = "Credit Card"


def add_to_all_profiles() -> list[str]:
	"""Return the profiles that got the method."""
	mode = ensure_mode()
	only_company = frappe.db.get_single_value("Helcim Settings", "company")
	added = []
	for profile in frappe.get_all("POS Profile", fields=["name", "company"], order_by="name"):
		if only_company and profile.company != only_company:
			continue
		if frappe.db.exists(
			"POS Payment Method",
			{"parent": profile.name, "parenttype": "POS Profile", "mode_of_payment": mode},
		):
			continue
		if not ensure_account(mode, profile.company):
			print(f"Helcim: {profile.name} was skipped, because {profile.company} has no bank account group.")
			continue
		# Only this row is added. Saving the whole profile could fail on something unrelated.
		doc = frappe.get_doc("POS Profile", profile.name)
		doc.append("payments", {"mode_of_payment": mode, "default": 0}).db_insert()
		doc.clear_cache()
		added.append(profile.name)
	return added


def add_to_new_profile(doc, method=None) -> None:
	"""doc_events hook: POS Profile.before_validate."""
	if not doc.is_new() or not doc.company:
		return
	only_company = frappe.db.get_single_value("Helcim Settings", "company")
	if only_company and doc.company != only_company:
		return
	mode = ensure_mode()
	if any(row.mode_of_payment == mode for row in doc.payments):
		return
	if ensure_account(mode, doc.company):
		doc.append("payments", {"mode_of_payment": mode, "default": 0})


def ensure_mode() -> str:
	"""The method chosen in Helcim Settings, or a new one that is then chosen there."""
	mode = frappe.db.get_single_value("Helcim Settings", "mode_of_payment")
	if mode:
		return mode
	if not frappe.db.exists("Mode of Payment", DEFAULT_MODE):
		frappe.get_doc(
			{"doctype": "Mode of Payment", "mode_of_payment": DEFAULT_MODE, "type": "Bank", "enabled": 1}
		).insert(ignore_permissions=True)
	# The submit check needs to know the method, also while Helcim is off.
	frappe.db.set_single_value("Helcim Settings", "mode_of_payment", DEFAULT_MODE)
	return DEFAULT_MODE


def ensure_account(mode: str, company: str) -> str | None:
	"""ERPNext requires an account per company. Use the card or bank account before adding one."""
	account = _account_of(mode, company)
	if account:
		return account
	account = (
		_account_of(CARD_MODE, company)
		or _usable(frappe.db.get_value("Company", company, "default_bank_account"))
		or _create_account(mode, company)
	)
	if account:
		doc = frappe.get_doc("Mode of Payment", mode)
		doc.append("accounts", {"company": company, "default_account": account})
		doc.save(ignore_permissions=True)
	return account


def _account_of(mode: str, company: str) -> str | None:
	return frappe.db.get_value(
		"Mode of Payment Account", {"parent": mode, "company": company}, "default_account"
	)


def _usable(account: str | None) -> str | None:
	filters = {"name": account, "is_group": 0, "disabled": 0, "account_type": "Bank"}
	return account if account and frappe.db.exists("Account", filters) else None


def _create_account(name: str, company: str) -> str | None:
	existing = frappe.db.get_value("Account", {"account_name": name, "company": company, "is_group": 0})
	if existing:
		return _usable(existing)
	parent = frappe.db.get_value(
		"Account", {"company": company, "account_type": "Bank", "is_group": 1}, order_by="lft"
	)
	if not parent:
		return None
	account = frappe.get_doc(
		{
			"doctype": "Account",
			"account_name": name,
			"account_type": "Bank",
			"parent_account": parent,
			"company": company,
		}
	)
	return account.insert(ignore_permissions=True).name


def not_set_up_message(settings) -> str:
	"""Why Helcim can't take a card yet, for the cashier, or an empty string."""
	if settings and settings.enabled:
		field = "test_api_token" if settings.test_mode else "api_token"
		if settings.get_password(field, raise_exception=False):
			return ""
	return (
		"Helcim isn't set up yet, so no card was charged. Choose another payment method, "
		"or ask a manager to finish Helcim Settings."
	)
