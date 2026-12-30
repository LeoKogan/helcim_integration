"""Submit and cancel guards for POS Invoice and Sales Invoice.

The cashier cannot complete an order that has a Helcim tender unless an
Approved Helcim Transaction covers that amount. Cash and other modes are not
checked. A return cannot be submitted until the card refund or void is recorded.

Cancelling a submitted card sale is blocked until the card is refunded or
reversed. When Helcim Settings has automatic reverse enabled, an open-batch
full void is attempted first.
"""

from __future__ import annotations

import frappe

from helcim_integration.api.state import (
	cancellation_decision,
	evaluate_submission,
	open_charge_message,
	plan_card_return,
	select_supporting_transactions,
	to_cents,
)
from helcim_integration.pos_profiles import not_set_up_message

_FIELDS = [
	"name",
	"status",
	"transaction_type",
	"amount",
	"transaction_id",
	"card_type",
	"card_batch_id",
	"invoice_doctype",
	"invoice",
	"rechecked",
]


def before_submit(doc, method=None):
	# This check also runs while Helcim is off. The payment method is on every register,
	# and an amount on it would otherwise be recorded without any card being charged.
	context = _context(doc, only_enabled=False)
	if context is None:
		_check_open_charge(doc)
		return
	result = evaluate_submission(
		helcim_amount=context["amount"],
		transactions=context["transactions"],
		is_return=context["is_return"],
		is_consolidated=context["is_consolidated"],
	)
	if not result.ok:
		message = result.message
		if not context["is_return"] and not context["transactions"]:
			message = not_set_up_message(context["settings"]) or message
		frappe.throw(message, title="Helcim payment")


def _check_open_charge(doc) -> None:
	"""Stop a sale from being paid another way while the card may be charged as well."""
	if _settings_for(doc) is None or getattr(doc, "is_consolidated", 0) or getattr(doc, "is_return", 0):
		return
	message = open_charge_message(_fetch(doc.doctype, doc.name))
	if message:
		frappe.throw(message, title="Helcim payment")


def before_cancel(doc, method=None):
	context = _context(doc)
	if context is None or context["is_return"]:
		return
	originals = [
		row
		for row in context["transactions"]
		if row.get("transaction_type") == "Purchase" and row.get("status") in {"Approved", "Refunded", "Reversed"}
	]
	plan = "unknown"
	if len(originals) == 1 and originals[0].get("status") == "Approved":
		plan = _plan_for_original(originals[0], context["amount"])
	decision = cancellation_decision(
		helcim_amount=context["amount"],
		transactions=context["transactions"],
		auto_reverse=context["auto_reverse"],
		plan=plan,
	)
	if decision["action"] == "allow":
		return
	if decision["action"] == "reverse":
		from helcim_integration.api.pos import reverse_transaction

		# reverse_transaction commits the Reverse row before Helcim is called, so
		# the void is on record even if this cancel fails afterwards.
		result = reverse_transaction(originals[0]["name"], invoice=doc.name, invoice_doctype=doc.doctype) or {}
		if result.get("status") != "Reversed":
			frappe.throw(
				"Helcim did not confirm the void, so the invoice was not cancelled. "
				+ (result.get("message") or f"Status: {result.get('status') or 'unknown'}."),
				title="Helcim payment",
			)
		return
	frappe.throw(decision["message"], title="Helcim payment")


def _context(doc, only_enabled=True):
	settings = _settings_for(doc, only_enabled)
	if settings is None:
		return None
	amount = _helcim_amount(doc, settings.mode_of_payment)
	if to_cents(amount) == 0:
		return None
	pos_invoices = _pos_invoices(doc)
	is_consolidated = bool(getattr(doc, "is_consolidated", 0))
	rows = _load_transactions(doc, pos_invoices)
	supporting = select_supporting_transactions(
		rows,
		doctype=doc.doctype,
		name=doc.name,
		is_consolidated=is_consolidated,
		referenced_pos_invoices=pos_invoices,
	)
	return {
		"settings": settings,
		"amount": amount,
		"transactions": supporting,
		"is_return": bool(getattr(doc, "is_return", 0)),
		"is_consolidated": is_consolidated,
		"auto_reverse": bool(settings.auto_reverse_on_cancel),
	}


def _settings_for(doc, only_enabled=True):
	if not frappe.db.exists("DocType", "Helcim Settings"):
		return None
	settings = frappe.get_single("Helcim Settings")
	if not settings.mode_of_payment or (only_enabled and not settings.enabled):
		return None
	company = getattr(doc, "company", None)
	if settings.company and company and settings.company != company:
		return None
	return settings


def _helcim_amount(doc, mode: str) -> float:
	total = 0.0
	for row in doc.get("payments") or []:
		if row.get("mode_of_payment") == mode:
			total += float(row.get("amount") or 0)
	return total


def _pos_invoices(doc) -> list[str]:
	names = []
	for item in doc.get("items") or []:
		pos_invoice = item.get("pos_invoice") if hasattr(item, "get") else None
		if pos_invoice:
			names.append(pos_invoice)
	if doc.doctype == "Sales Invoice":
		linked = frappe.get_all(
			"POS Invoice",
			filters={"consolidated_invoice": doc.name},
			pluck="name",
		)
		names.extend(linked or [])
	return list(dict.fromkeys(names))


def _load_transactions(doc, pos_invoices: list[str]) -> list[dict]:
	rows = _fetch(doc.doctype, doc.name)
	for name in pos_invoices:
		rows.extend(_fetch("POS Invoice", name))
	return rows


def _fetch(doctype: str, name: str) -> list[dict]:
	return frappe.get_all(
		"Helcim Transaction",
		filters={"invoice_doctype": doctype, "invoice": name},
		fields=_FIELDS,
		limit=200,
	)


def _plan_for_original(original: dict, helcim_amount) -> str:
	if not original.get("card_batch_id"):
		return "unknown"
	try:
		from helcim_integration.api.client import HelcimError
		from helcim_integration.api.pos import get_client
		from helcim_integration.api.state import batch_is_closed

		response = get_client().get_card_batch(original["card_batch_id"])
		closed = batch_is_closed(response.data)
	except (HelcimError, frappe.ValidationError, frappe.DoesNotExistError):
		return "unknown"
	full = to_cents(helcim_amount) == to_cents(original.get("amount"))
	return plan_card_return(card_type=original.get("card_type"), is_full_amount=full, batch_closed=closed)
