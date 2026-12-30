"""Pure transaction rules for Helcim POS payments.

Nothing in this module imports Frappe or talks to Helcim. The whitelisted
methods, the webhook, the submit guard, and the scheduler all call these
functions so the same rules can be unit-tested with plain dicts.

Status values match the Helcim Transaction DocType:
Pending, Approved, Declined, Cancelled, Timed Out, Refunded, Reversed.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

PURCHASE = "Purchase"
REFUND = "Refund"
REVERSE = "Reverse"

PENDING = "Pending"
APPROVED = "Approved"
DECLINED = "Declined"
CANCELLED = "Cancelled"
TIMED_OUT = "Timed Out"
REFUNDED = "Refunded"
REVERSED = "Reversed"

TERMINAL_FAILURES = {DECLINED, CANCELLED}
SALE_STATUSES_THAT_HAPPENED = {APPROVED, REFUNDED, REVERSED}
REFUND_DONE_STATUSES = {REFUNDED, REVERSED, APPROVED}

# Helcim returns DB for Canadian Interac debit. IN is included because some
# responses label Interac that way. Both must be refunded on the reader.
DEBIT_CARD_TYPES = {"DB", "IN", "DEBIT", "INTERAC"}

_HELCIM_STATUS = {
	"APPROVED": APPROVED,
	"APPROVAL": APPROVED,
	"SUCCESS": APPROVED,
	"DECLINED": DECLINED,
	"DECLINE": DECLINED,
	"CANCELLED": CANCELLED,
	"CANCELED": CANCELLED,
}

_REDACT_KEYS = {
	"cardtoken",
	"token",
	"api-token",
	"api_token",
	"apitoken",
	"verifier",
	"verifiertoken",
	"webhook_verifier_token",
	"password",
	"secret",
	"cvv",
	"cardcvv",
	"cvvresponse",
}

_PAN_RE = re.compile(r"^\d{13,19}$")


@dataclass
class GuardResult:
	ok: bool
	message: str = ""


@dataclass
class ApplyDecision:
	"""What to do when Helcim reports a final status for an attempt we already stored."""

	new_status: str
	apply_payment: bool = False
	clear_payment: bool = False
	late_approval: bool = False
	orphan: bool = False
	hold: bool = False
	message: str = ""


@dataclass
class StartDecision:
	allowed: bool
	message: str = ""


def to_cents(value: Any) -> int:
	quantized = Decimal(str(value or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
	return int(quantized * 100)


def amounts_equal(left: Any, right: Any) -> bool:
	return to_cents(left) == to_cents(right)


def is_debit_card(card_type: str | None) -> bool:
	return (card_type or "").strip().upper() in DEBIT_CARD_TYPES


def map_helcim_status(status: str | None) -> str | None:
	if not status:
		return None
	return _HELCIM_STATUS.get(str(status).strip().upper())


def make_invoice_number(
	invoice_name: str,
	attempt: int,
	existing: Iterable[str],
	is_taken: Callable[[str], bool] | None = None,
) -> str:
	"""Build a short unique invoiceNumber for one charge attempt.

	Helcim does not publish a maximum length. Keep it within 20 characters,
	and never reuse a number after decline, cancel, or timeout.

	``existing`` holds this invoice's own numbers. ``is_taken`` checks the
	whole table: a long invoice name is shortened, so two invoices can share a
	prefix (amendments such as ``-1``, or returns from the same series).
	When a name is too long, its end is kept, because that is where the
	series counter lives.
	"""
	taken = set(existing or [])
	cleaned = re.sub(r"[^A-Za-z0-9]", "", invoice_name or "") or "INV"
	number = max(int(attempt or 1), 1)
	for _ in range(1000):
		suffix = f"-A{number}"
		room = 20 - len(suffix)
		base = cleaned if len(cleaned) <= room else cleaned[-room:]
		candidate = f"{base}{suffix}"
		if candidate not in taken and not (is_taken and is_taken(candidate)):
			return candidate
		number += 1
	raise RuntimeError("Could not allocate a unique Helcim invoice number.")


def choose_terminal(terminals: Sequence[Mapping[str, Any]], requested: str | None = None) -> Mapping[str, Any]:
	"""Pick the device for a POS Profile. Raises ValueError when the cashier must choose."""
	active = [row for row in terminals if row.get("is_active")]
	if requested:
		needle = str(requested).strip()
		matches = [
			row
			for row in active
			if needle in {str(row.get("name") or ""), str(row.get("nickname") or ""), str(row.get("device_code") or "")}
		]
		if len(matches) == 1:
			return matches[0]
		raise ValueError("Choose an active Helcim terminal for this POS Profile.")
	if not active:
		raise ValueError("No active Helcim terminal is mapped to this POS Profile.")
	if len(active) == 1:
		return active[0]
	defaults = [row for row in active if row.get("is_default")]
	if len(defaults) == 1:
		return defaults[0]
	raise ValueError("This POS Profile has more than one terminal. Choose one.")


def assert_can_start_purchase(attempts: Sequence[Mapping[str, Any]], *, device_has_pending: bool, amount: Any) -> None:
	"""Refuse a new card charge that could double-bill the customer or the device."""
	decision = evaluate_start(attempts, device_has_pending=device_has_pending, amount=amount)
	if not decision.allowed:
		raise ValueError(decision.message)


def evaluate_start(attempts: Sequence[Mapping[str, Any]], *, device_has_pending: bool, amount: Any) -> StartDecision:
	if to_cents(amount) <= 0:
		return StartDecision(False, "Amount to charge must be greater than zero.")
	if device_has_pending:
		return StartDecision(False, "That terminal already has a payment in progress.")
	for txn in attempts:
		if txn.get("transaction_type") != PURCHASE:
			continue
		status = txn.get("status")
		if status == PENDING:
			return StartDecision(False, "This invoice already has a card payment in progress.")
		if status == APPROVED:
			return StartDecision(
				False,
				"This invoice already has an approved card payment. Do not charge it again.",
			)
		if status == TIMED_OUT and not txn.get("rechecked"):
			return StartDecision(
				False,
				"A previous charge timed out and has not been rechecked. "
				"Recheck it before charging again so the customer is not billed twice.",
			)
	return StartDecision(True, "")


def classify_approval(
	*,
	invoice_docstatus: int,
	payment_already_applied: bool,
	other_attempts: Sequence[Mapping[str, Any]],
) -> str:
	"""Return apply, already_applied, orphan, or hold. Never means 'charge again'."""
	if payment_already_applied:
		return "already_applied"
	if int(invoice_docstatus or 0) == 1:
		return "orphan"
	if any(
		row.get("transaction_type") == PURCHASE and row.get("status") == APPROVED for row in other_attempts
	):
		return "orphan"
	if any(row.get("status") == PENDING for row in other_attempts):
		return "hold"
	return "apply"


def decide_poll_update(
	*,
	current_status: str,
	helcim_status: str | None,
	invoice_docstatus: int = 0,
	payment_already_applied: bool = False,
	other_attempts: Sequence[Mapping[str, Any]] = (),
) -> ApplyDecision:
	"""Map a Helcim card-transaction status onto our row, including late approval."""
	mapped = map_helcim_status(helcim_status)
	if mapped is None:
		return ApplyDecision(new_status=current_status, message="Helcim has no final status yet.")

	if current_status in {REFUNDED, REVERSED}:
		# Helcim reports the sale itself as approved for ever. The refund or void
		# is a separate transaction, so a recheck must not undo it here.
		return ApplyDecision(new_status=current_status)

	if current_status == DECLINED and mapped == DECLINED:
		return ApplyDecision(new_status=current_status)

	if current_status == APPROVED and mapped == APPROVED:
		action = classify_approval(
			invoice_docstatus=invoice_docstatus,
			payment_already_applied=payment_already_applied,
			other_attempts=other_attempts,
		)
		return ApplyDecision(
			new_status=APPROVED,
			apply_payment=action == "apply",
			message="Already approved.",
		)

	if mapped == APPROVED:
		action = classify_approval(
			invoice_docstatus=invoice_docstatus,
			payment_already_applied=payment_already_applied,
			other_attempts=other_attempts,
		)
		late = current_status in {TIMED_OUT, CANCELLED}
		if action == "apply":
			return ApplyDecision(
				new_status=APPROVED,
				apply_payment=True,
				late_approval=late,
				message="Card payment approved."
				if not late
				else "The card was approved after the wait ended. Apply this payment. Do not charge again.",
			)
		if action == "already_applied":
			return ApplyDecision(new_status=APPROVED, late_approval=late, message="Payment is already on the invoice.")
		if action == "hold":
			return ApplyDecision(
				new_status=APPROVED,
				late_approval=True,
				hold=True,
				message=(
					"Helcim approved this attempt while another charge is still in progress. "
					"The payment was not applied automatically. Do not start another charge."
				),
			)
		return ApplyDecision(
			new_status=APPROVED,
			late_approval=late,
			orphan=True,
			message=(
				"Helcim approved a charge that cannot be applied to this invoice automatically. "
				"Do not refund it from here and do not charge the card again. A manager needs to reconcile it."
			),
		)

	if mapped == DECLINED:
		return ApplyDecision(
			new_status=DECLINED,
			clear_payment=current_status in {PENDING, TIMED_OUT},
			message="The card was declined. The invoice is still a draft.",
		)
	if mapped == CANCELLED:
		return ApplyDecision(
			new_status=CANCELLED,
			clear_payment=False,
			message="The reader cancelled the payment. Retrying will use a new invoice number.",
		)
	return ApplyDecision(new_status=current_status)


DEFAULT_TERMINAL_TIMEOUT_SECONDS = 30


def terminal_timeout(value) -> int:
	"""Use the configured card wait, or 30 seconds when it is empty or invalid."""
	seconds = int(value or 0)
	return seconds if seconds > 0 else DEFAULT_TERMINAL_TIMEOUT_SECONDS


def decide_timeout(*, current_status: str, age_seconds: float, timeout_seconds: int, helcim_has_result: bool) -> bool:
	"""True when a Pending attempt with no Helcim result should become Timed Out."""
	if current_status != PENDING or helcim_has_result:
		return False
	limit = terminal_timeout(timeout_seconds)
	return age_seconds >= limit


def extract_transactions(payload: Any) -> list[dict]:
	"""Normalize list and detail responses. Helcim's list endpoint returns an array."""
	if isinstance(payload, list):
		return [row for row in payload if isinstance(row, dict)]
	if isinstance(payload, dict):
		for key in ("transactions", "data", "cardTransactions", "results"):
			value = payload.get(key)
			if isinstance(value, list):
				return [row for row in value if isinstance(row, dict)]
		if payload.get("transactionId") or payload.get("status") or payload.get("invoiceNumber"):
			return [payload]
	return []


def pick_transaction(
	rows: Sequence[Mapping[str, Any]],
	*,
	invoice_number: str,
	amount: Any = None,
) -> dict | None:
	"""Choose the Helcim row for this attempt. Prefer an exact invoice number and an approval."""
	matches = [
		dict(row)
		for row in rows
		if str(row.get("invoiceNumber") or "") == str(invoice_number or "")
	]
	pool = matches or []
	if amount is not None and pool:
		same_amount = [row for row in pool if amounts_equal(row.get("amount"), amount)]
		if same_amount:
			pool = same_amount
	if not pool:
		return None
	approved = [row for row in pool if map_helcim_status(row.get("status")) == APPROVED]
	return approved[0] if approved else pool[0]


def batch_is_closed(payload: Any) -> bool | None:
	if not isinstance(payload, dict) or "closed" not in payload:
		return None
	return bool(payload.get("closed"))


def plan_card_return(*, card_type: str | None, is_full_amount: bool, batch_closed: bool | None) -> str:
	"""Choose reverse, refund, debit_refund, debit_wait, or unknown.

	A full return against an open batch is a void (``POST /payment/reverse``).
	Anything else on a credit card is ``POST /payment/refund``. Interac (DB / IN)
	goes back to the reader with the original card, and Helcim only accepts
	that once the sale's batch has closed. A partial debit return on an open
	batch therefore has to wait for the batch to close (``debit_wait``).
	"""
	if batch_closed is False and is_full_amount:
		return "reverse"
	if is_debit_card(card_type):
		if batch_closed is True:
			return "debit_refund"
		if batch_closed is False:
			return "debit_wait"
		return "unknown"
	if batch_closed is True or (batch_closed is False and not is_full_amount):
		return "refund"
	if batch_closed is None and not is_full_amount:
		return "refund"
	return "unknown"


def sum_cents(transactions: Sequence[Mapping[str, Any]], *, kinds: set[str], statuses: set[str]) -> int:
	total = 0
	seen = set()
	for txn in transactions:
		identity = txn.get("name") or txn.get("transaction_id") or id(txn)
		if identity in seen:
			continue
		if txn.get("transaction_type") not in kinds:
			continue
		if txn.get("status") not in statuses:
			continue
		seen.add(identity)
		total += to_cents(txn.get("amount"))
	return total


def select_supporting_transactions(
	transactions: Sequence[Mapping[str, Any]],
	*,
	doctype: str,
	name: str,
	is_consolidated: bool,
	referenced_pos_invoices: Iterable[str],
) -> list[dict]:
	"""Keep only Helcim rows that actually belong to the document being submitted.

	A copied ``reference_no`` from a different sale is not enough. Consolidated
	Sales Invoices are the exception: ERPNext merges payment rows and links the
	card charges through the POS Invoice names on the item rows.
	"""
	pos_invoices = {invoice for invoice in referenced_pos_invoices if invoice}
	chosen = []
	seen = set()
	for txn in transactions:
		identity = txn.get("name") or txn.get("transaction_id") or id(txn)
		if identity in seen:
			continue
		linked_here = txn.get("invoice_doctype") == doctype and txn.get("invoice") == name
		linked_pos = (
			doctype == "Sales Invoice"
			and is_consolidated
			and txn.get("invoice_doctype") == "POS Invoice"
			and txn.get("invoice") in pos_invoices
		)
		if linked_here or linked_pos:
			seen.add(identity)
			chosen.append(dict(txn))
	return chosen


def evaluate_submission(
	*,
	helcim_amount: Any,
	transactions: Sequence[Mapping[str, Any]],
	is_return: bool,
	is_consolidated: bool = False,
) -> GuardResult:
	"""Block submit when a Helcim tender is not backed by a finished Helcim Transaction.

	Zero means this tender is not Helcim (or the line is empty). Split tender is
	allowed: only the Helcim amount is checked. Cash and other modes are ignored
	by the caller before this function runs.
	"""
	cents = to_cents(helcim_amount)
	if cents == 0:
		return GuardResult(True, "")

	if is_return or cents < 0:
		needed = abs(cents)
		got = sum_cents(transactions, kinds={REFUND, REVERSE}, statuses=REFUND_DONE_STATUSES)
		if got != needed:
			return GuardResult(
				False,
				"This return has a Helcim card amount with no matching refund or void "
				f"({_fmt(got)} recorded, {_fmt(needed)} on the return). "
				"Refund or reverse the card payment before submitting.",
			)
		return GuardResult(True, "")

	if is_consolidated:
		# The cashier already passed the strict check on each POS Invoice.
		# Closing sums those charges onto one Sales Invoice payment row.
		got = sum_cents(
			transactions,
			kinds={PURCHASE},
			statuses=SALE_STATUSES_THAT_HAPPENED,
		)
		if got != cents:
			return GuardResult(
				False,
				"The consolidated Helcim card total does not match the approved "
				f"terminal payments on the included POS Invoices ({_fmt(got)} approved, {_fmt(cents)} on the invoice).",
			)
		return GuardResult(True, "")

	approved = sum_cents(transactions, kinds={PURCHASE}, statuses={APPROVED})
	if approved == cents:
		return GuardResult(True, "")

	if any(txn.get("transaction_type") == PURCHASE and txn.get("status") == PENDING for txn in transactions):
		return GuardResult(
			False,
			"A Helcim charge is still pending on the reader. Wait for the result before completing the order.",
		)
	if any(txn.get("transaction_type") == PURCHASE and txn.get("status") == TIMED_OUT for txn in transactions):
		return GuardResult(
			False,
			"The Helcim charge timed out. Recheck it before completing the order. Do not charge the card again until recheck finishes.",
		)
	return GuardResult(
		False,
		"The Helcim card amount does not match an approved card payment "
		f"({_fmt(approved)} approved, {_fmt(cents)} on the invoice).",
	)


def open_charge_message(transactions: Sequence[Mapping[str, Any]]) -> str:
	"""Why a sale without a Helcim amount can't be completed yet, or an empty string."""
	for txn in transactions:
		if txn.get("transaction_type") != PURCHASE:
			continue
		status = txn.get("status")
		if status == APPROVED:
			return (
				f"The card was already charged {_fmt(to_cents(txn.get('amount')))} for this sale. "
				"Open the payment screen again to load that payment."
			)
		if status == PENDING or (status == TIMED_OUT and not txn.get("rechecked")):
			return (
				"The reader may still charge the card for this sale. Press Recheck and wait for the result "
				"before taking another payment, so the customer does not pay twice."
			)
	return ""


def cancellation_decision(
	*,
	helcim_amount: Any,
	transactions: Sequence[Mapping[str, Any]],
	auto_reverse: bool,
	plan: str,
) -> dict:
	"""Decide whether cancel may proceed, should void first, or must stop."""
	cents = to_cents(helcim_amount)
	if cents == 0:
		return {"action": "allow", "message": ""}
	covered = sum_cents(transactions, kinds={REFUND, REVERSE}, statuses=REFUND_DONE_STATUSES)
	if covered >= abs(cents):
		return {"action": "allow", "message": ""}
	if auto_reverse and plan == "reverse" and cents > 0:
		return {"action": "reverse", "message": ""}
	if plan == "debit_refund":
		message = (
			"This Interac debit payment has to be refunded on the Helcim reader "
			"with the original card before the invoice can be cancelled."
		)
	elif plan == "debit_wait":
		message = (
			"This Interac debit payment is still in an open Helcim batch. A partial "
			"debit refund is only possible on the reader after the batch closes."
		)
	elif plan == "refund":
		message = (
			"The Helcim batch is closed, so this card payment must be refunded "
			"before the invoice can be cancelled."
		)
	elif plan == "reverse":
		message = (
			"This card payment is still in an open Helcim batch. Reverse it before "
			"cancelling the invoice, or enable automatic reverse on cancel in Helcim Settings."
		)
	else:
		message = (
			"Recheck the Helcim batch before cancelling. A full void is only safe while the batch is open."
		)
	return {"action": "block", "message": message}


def refundable_cents(original_amount: Any, existing: Sequence[Mapping[str, Any]]) -> int:
	done = sum_cents(existing, kinds={REFUND, REVERSE}, statuses=REFUND_DONE_STATUSES)
	return max(to_cents(original_amount) - done, 0)


def find_reusable_refund(existing: Sequence[Mapping[str, Any]], *, amount: Any) -> dict | None:
	"""Reuse an in-flight refund so a retry sends the same idempotency key and payload."""
	for txn in existing:
		if txn.get("transaction_type") not in {REFUND, REVERSE}:
			continue
		if txn.get("status") != PENDING:
			continue
		if not amounts_equal(txn.get("amount"), amount):
			continue
		if txn.get("idempotency_key"):
			return dict(txn)
	return None


def sanitize_card_number(value: str | None) -> str:
	"""Store a masked number only. Helcim's F6L4 value is 10 digits with no separator."""
	raw = (value or "").strip()
	if not raw:
		return ""
	digits = re.sub(r"\D", "", raw)
	if _PAN_RE.fullmatch(digits):
		return f"{digits[:6]}******{digits[-4:]}"
	if len(digits) == 10:
		return f"{digits[:6]}******{digits[-4:]}"
	if "*" in raw:
		kept = re.sub(r"[^0-9*]", "", raw)
		return kept[:32]
	if digits and len(digits) < 13:
		return f"{'*' * max(len(digits) - 4, 0)}{digits[-4:]}"[:32]
	return ""


def redact_payload(payload: Any) -> str:
	"""JSON for the audit log with card tokens and secrets removed."""
	cleaned = _redact(payload)
	try:
		text = json.dumps(cleaned, default=str, separators=(",", ":"), sort_keys=True)
	except TypeError:
		text = "{}"
	if len(text) > 20000:
		text = text[:20000]
	return text


def card_fields_from_payload(payload: Mapping[str, Any]) -> dict:
	"""Pull the fields we are allowed to store from a card-transaction record."""
	return {
		"transaction_id": str(payload.get("transactionId") or "") or None,
		"card_batch_id": str(payload.get("cardBatchId") or "") or None,
		"card_type": str(payload.get("cardType") or "").upper() or None,
		"card_number_masked": sanitize_card_number(str(payload.get("cardNumber") or "")),
		"approval_code": str(payload.get("approvalCode") or "") or None,
		"amount": payload.get("amount"),
		"currency": payload.get("currency"),
		"invoice_number": payload.get("invoiceNumber"),
		"status": map_helcim_status(payload.get("status")),
		"helcim_type": str(payload.get("type") or "").lower(),
	}


def terminal_cancel_invoice_number(payload: Mapping[str, Any]) -> str:
	data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
	return str(data.get("invoiceNumber") or "")


def terminal_cancel_device_code(payload: Mapping[str, Any]) -> str:
	data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
	return str(data.get("deviceCode") or "")


def _fmt(cents: int) -> str:
	sign = "-" if cents < 0 else ""
	cents = abs(cents)
	return f"{sign}{cents // 100}.{cents % 100:02d}"


def reconcile_rows(
	helcim_rows: Sequence[Mapping[str, Any]],
	local_rows: Sequence[Mapping[str, Any]],
) -> list[dict]:
	"""Compare Helcim card transactions with local audit rows.

	The daily job stores these codes on Helcim Transaction.reconciliation_status
	or logs Helcim-only orphans for a manager. Nothing is refunded automatically.
	"""
	local_by_id = {}
	for row in local_rows:
		txn_id = str(row.get("transaction_id") or "")
		if txn_id:
			local_by_id[txn_id] = row

	helcim_by_id = {}
	issues = []
	for remote in helcim_rows:
		txn_id = str(remote.get("transactionId") or "")
		if not txn_id:
			continue
		helcim_by_id[txn_id] = remote
		remote_status = map_helcim_status(remote.get("status"))
		local = local_by_id.get(txn_id)
		if local is None:
			if remote_status == APPROVED:
				issues.append(
					{
						"code": "Orphan On Helcim",
						"transaction_id": txn_id,
						"invoice_number": remote.get("invoiceNumber") or "",
						"message": "Helcim approved this card transaction and ERPNext has no matching row.",
					}
				)
			continue
		amounts_present = remote.get("amount") is not None and local.get("amount") is not None
		if amounts_present and not amounts_equal(remote.get("amount"), local.get("amount")):
			issues.append(
				{
					"code": "Amount Mismatch",
					"transaction_id": txn_id,
					"invoice_number": local.get("invoice_number") or remote.get("invoiceNumber") or "",
					"message": "Helcim amount does not match the Helcim Transaction amount.",
				}
			)
		remote_type = str(remote.get("type") or "").lower()
		if remote_type in {"refund", "reverse"} and local.get("transaction_type") == PURCHASE:
			issues.append(
				{
					"code": "Refund Missing",
					"transaction_id": txn_id,
					"invoice_number": local.get("invoice_number") or "",
					"message": "Helcim has a refund or void that is not recorded as its own Helcim Transaction.",
				}
			)

	for row in local_rows:
		txn_id = str(row.get("transaction_id") or "")
		if not txn_id or row.get("status") not in SALE_STATUSES_THAT_HAPPENED:
			continue
		if txn_id not in helcim_by_id:
			issues.append(
				{
					"code": "Missing On Helcim",
					"transaction_id": txn_id,
					"invoice_number": row.get("invoice_number") or "",
					"message": "ERPNext has a finished Helcim Transaction that was not in the Helcim list.",
				}
			)
	return issues


def _redact(value: Any) -> Any:
	if isinstance(value, Mapping):
		cleaned = {}
		for key, item in value.items():
			if str(key).lower() in _REDACT_KEYS:
				continue
			if str(key).lower() == "cardnumber":
				cleaned[key] = sanitize_card_number(str(item or ""))
				continue
			cleaned[key] = _redact(item)
		return cleaned
	if isinstance(value, list):
		return [_redact(item) for item in value]
	if isinstance(value, str) and _PAN_RE.fullmatch(value):
		return sanitize_card_number(value)
	return value
