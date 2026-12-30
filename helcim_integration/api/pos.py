"""Whitelisted POS methods. The API token never leaves this module.

Hardware purchase returns 202 when the reader has been asked to take a card.
That row stays Pending until a webhook or a poll reads ``GET /card-transactions``.
A second purchase for the same device is refused while one row is Pending,
because Helcim discards the extra request instead of queueing it.
"""

from __future__ import annotations

from typing import Any

import frappe
from frappe.utils import flt, get_datetime, now, time_diff_in_seconds

from helcim_integration.api.client import (
	HelcimAPIError,
	HelcimClient,
	HelcimError,
	money,
)
from helcim_integration.api.state import (
	APPROVED,
	CANCELLED,
	PENDING,
	PURCHASE,
	REFUND,
	REVERSE,
	TIMED_OUT,
	ApplyDecision,
	amounts_equal,
	assert_can_start_purchase,
	batch_is_closed,
	card_fields_from_payload,
	choose_terminal,
	decide_poll_update,
	decide_timeout,
	extract_transactions,
	find_reusable_refund,
	is_debit_card,
	make_invoice_number,
	pick_transaction,
	plan_card_return,
	redact_payload,
	refundable_cents,
	terminal_timeout,
	to_cents,
)
from helcim_integration.pos_profiles import not_set_up_message

REFUND_ROLES = {"System Manager", "Accounts Manager", "Sales Manager"}
CHARGE_ROLES = REFUND_ROLES | {"Sales User"}
_TRANSACTION_FIELDS = [
	"name",
	"status",
	"transaction_type",
	"amount",
	"currency",
	"invoice_number",
	"transaction_id",
	"card_batch_id",
	"card_type",
	"device_code",
	"invoice_doctype",
	"invoice",
	"idempotency_key",
	"rechecked",
	"original_transaction",
	"webhook_id",
	"orphan_approval",
	"error_message",
]


def _require_login() -> None:
	user = getattr(frappe.session, "user", None)
	if not user or user == "Guest":
		frappe.throw("You need to be logged in.", frappe.AuthenticationError)


def _roles() -> set[str]:
	return set(frappe.get_roles() or [])


def _require_refund_role() -> None:
	_require_login()
	if not _can_refund():
		frappe.throw(
			"You cannot refund or reverse a Helcim payment. Ask a manager, or have your role added "
			"under Roles That May Refund in Helcim Settings.",
			frappe.PermissionError,
		)


def _can_refund() -> bool:
	"""The three manager roles, plus the roles chosen in Helcim Settings."""
	roles = _roles()
	if roles & REFUND_ROLES:
		return True
	settings = _settings(required=False)
	return bool(roles & {row.get("role") for row in (settings.get("refund_roles") or [])}) if settings else False


def _settings(*, required: bool = True):
	if not frappe.db.exists("DocType", "Helcim Settings"):
		if required:
			frappe.throw("Helcim Settings is not installed.")
		return None
	settings = frappe.get_single("Helcim Settings")
	if required and not settings.enabled:
		frappe.throw("Helcim is disabled. Enable it in Helcim Settings.")
	return settings


def _token(settings) -> str:
	"""Both tokens go to the same host, so Test Mode must never fall back to the live one."""
	if settings.test_mode:
		token = settings.get_password("test_api_token", raise_exception=False)
		if not token:
			frappe.throw("Test Mode is on, but Helcim Settings has no Test API Token.")
		return token
	return settings.get_password("api_token", raise_exception=False) or ""


def get_client(settings=None) -> HelcimClient:
	"""Build the HTTP client from Helcim Settings. Tests replace this function."""
	settings = settings or _settings()
	try:
		return HelcimClient(
			api_token=_token(settings),
			test_mode=bool(settings.test_mode),
			timeout=int(settings.http_timeout_seconds or 30),
		)
	except HelcimError as exc:
		frappe.throw(str(exc))


def _request_ip() -> str:
	return (getattr(frappe.local, "request_ip", None) or "127.0.0.1").strip()


def _load_invoice(doctype: str, name: str):
	if doctype not in {"POS Invoice", "Sales Invoice"}:
		frappe.throw("Helcim can only be applied to a POS Invoice or a Sales Invoice.")
	return frappe.get_doc(doctype, name)


def _assert_can_charge(inv) -> None:
	_require_login()
	if _roles() & REFUND_ROLES:
		return
	profile = getattr(inv, "pos_profile", None)
	if profile and frappe.db.exists("POS Profile User", {"parent": profile, "user": frappe.session.user}):
		return
	open_profile = profile and _open_to_all(profile)
	if ("Sales User" in _roles() or open_profile) and frappe.has_permission(inv.doctype, "write", doc=inv.name):
		return
	frappe.throw("You cannot charge Helcim for this invoice.", frappe.PermissionError)


def _open_to_all(pos_profile: str) -> bool:
	"""ERPNext lets everyone use a POS Profile that lists no users."""
	return not frappe.db.exists("POS Profile User", {"parent": pos_profile})


def _assert_can_use_profile(pos_profile: str | None) -> None:
	"""Managers, Sales Users, and anyone who can sell on this POS Profile may use its readers."""
	_require_login()
	roles = _roles()
	if roles & CHARGE_ROLES:
		return
	if pos_profile and frappe.db.exists("POS Profile User", {"parent": pos_profile, "user": frappe.session.user}):
		return
	if pos_profile and _open_to_all(pos_profile) and frappe.has_permission("Sales Invoice", "create"):
		return
	frappe.throw("You cannot use this Helcim terminal.", frappe.PermissionError)


def _assert_can_view_transaction(doc) -> None:
	"""Only someone who could charge the linked invoice may read or recheck an attempt."""
	_require_login()
	if _roles() & REFUND_ROLES:
		return
	if not (doc.invoice_doctype and doc.invoice):
		frappe.throw("You cannot view this Helcim transaction.", frappe.PermissionError)
	try:
		inv = _load_invoice(doc.invoice_doctype, doc.invoice)
	except frappe.DoesNotExistError:
		frappe.throw("You cannot view this Helcim transaction.", frappe.PermissionError)
	_assert_can_charge(inv)


def _assert_invoice_ready(inv, settings) -> None:
	if int(getattr(inv, "docstatus", 0) or 0) != 0:
		frappe.throw("Charge the reader from a draft invoice. Submitted invoices cannot take a new card payment.")
	if settings.company and getattr(inv, "company", None) and settings.company != inv.company:
		frappe.throw("This invoice is for a different company than Helcim Settings.")
	if settings.currency and getattr(inv, "currency", None) and settings.currency != inv.currency:
		frappe.throw(
			f"Invoice currency {inv.currency} does not match the Helcim currency {settings.currency}."
		)


def _invoice_number_taken(candidate: str) -> bool:
	return bool(frappe.db.exists("Helcim Transaction", {"invoice_number": candidate}))


def _next_invoice_number(inv_name: str, attempts: list[dict]) -> str:
	return make_invoice_number(
		inv_name,
		len(attempts) + 1,
		[row.get("invoice_number") for row in attempts],
		is_taken=_invoice_number_taken,
	)


def _transactions_for_invoice(doctype: str, name: str) -> list[dict]:
	return frappe.get_all(
		"Helcim Transaction",
		filters={"invoice_doctype": doctype, "invoice": name},
		fields=_TRANSACTION_FIELDS,
		order_by="creation asc",
		limit=100,
	)


def _device_has_pending(device_code: str) -> bool:
	rows = frappe.get_all(
		"Helcim Transaction",
		filters={"device_code": device_code, "status": PENDING},
		fields=["name"],
		limit=1,
	)
	return bool(rows)


def _terminals_for_profile(pos_profile: str) -> list[dict]:
	return frappe.get_all(
		"Helcim Terminal",
		filters={"pos_profile": pos_profile},
		fields=["name", "nickname", "device_code", "is_default", "is_active", "device_model"],
		limit=20,
	)


def _lock_row(doctype: str, name: str | None) -> None:
	"""``SELECT ... FOR UPDATE`` on one row. Held until the next commit."""
	if name:
		frappe.db.get_value(doctype, name, "name", for_update=True)


def _status_payload(doc, **extra) -> dict:
	return {
		"transaction": doc.name,
		"status": doc.status,
		"transaction_type": doc.transaction_type,
		"transaction_id": doc.transaction_id,
		"invoice": doc.invoice,
		"invoice_doctype": doc.invoice_doctype,
		"invoice_number": doc.invoice_number,
		"amount": flt(doc.amount),
		"currency": doc.currency,
		"card_type": doc.card_type,
		"late_approval": bool(doc.late_approval),
		"orphan_approval": bool(doc.orphan_approval),
		"error_message": doc.error_message,
		"message": extra.pop("message", doc.error_message or ""),
		**extra,
	}


def _publish(doc, message: str) -> None:
	# The POS page is not a form view, so it may not be in the invoice's
	# document room. Send to the cashier who started the attempt as well.
	payload = _status_payload(doc, message=message)
	frappe.publish_realtime(
		"helcim_payment_update",
		payload,
		doctype=doc.invoice_doctype,
		docname=doc.invoice,
		after_commit=True,
	)
	owner = doc.get("owner") if hasattr(doc, "get") else None
	if owner and owner not in {"Guest", "Administrator"}:
		frappe.publish_realtime("helcim_payment_update", payload, user=owner, after_commit=True)


def _payment_account(mode: str, company: str) -> str | None:
	if not mode or not company:
		return None
	return frappe.db.get_value(
		"Mode of Payment Account",
		{"parent": mode, "company": company},
		"default_account",
	)


def _payment_already_applied(inv, doc) -> bool:
	if inv is None:
		return False
	txn_id = str(doc.transaction_id or "")
	for row in inv.get("payments") or []:
		reference = str(row.get("reference_no") or "")
		linked = str(row.get("helcim_transaction") or "")
		same_attempt = (txn_id and reference == txn_id) or (linked and linked == doc.name)
		if same_attempt and amounts_equal(row.get("amount"), doc.amount):
			return True
	return False


def _apply_payment_row(inv, doc) -> None:
	"""Write the approved amount onto the Helcim mode row. Cash rows are left alone."""
	mode = frappe.db.get_single_value("Helcim Settings", "mode_of_payment")
	if not mode:
		frappe.throw("Set the Helcim Mode of Payment before applying a card payment.")
	target = None
	for row in inv.get("payments") or []:
		if row.get("mode_of_payment") == mode:
			target = row
			break
	if target is None:
		target = inv.append("payments", {"mode_of_payment": mode, "amount": 0})
	already = str(target.get("reference_no") or "") == str(doc.transaction_id or "") and amounts_equal(
		target.get("amount"), doc.amount
	)
	target.amount = flt(doc.amount)
	target.reference_no = str(doc.transaction_id or "")
	_set_optional_payment_fields(target, doc)
	if not target.get("account"):
		account = _payment_account(mode, getattr(inv, "company", None))
		if account:
			target.account = account
	if not already:
		inv.save(ignore_permissions=True)


def _find_by_invoice_number(invoice_number: str):
	name = frappe.db.get_value("Helcim Transaction", {"invoice_number": invoice_number}, "name")
	if not name:
		return None
	return frappe.get_doc("Helcim Transaction", name)


def _save_remote_fields(doc, payload: dict, webhook_id: str | None = None) -> dict:
	fields = card_fields_from_payload(payload)
	if fields.get("transaction_id"):
		doc.transaction_id = fields["transaction_id"]
	if fields.get("card_batch_id"):
		doc.card_batch_id = fields["card_batch_id"]
	if fields.get("card_type"):
		doc.card_type = fields["card_type"]
	if fields.get("card_number_masked"):
		doc.card_number_masked = fields["card_number_masked"]
	if fields.get("approval_code"):
		doc.approval_code = fields["approval_code"]
	doc.raw_response = redact_payload(payload)
	if webhook_id and not doc.webhook_id:
		doc.webhook_id = webhook_id
	return fields


def _decision_for_payload(doc, payload: dict, invoice) -> ApplyDecision:
	"""Purchases use the late-approval rules. Refunds and voids must not be treated as a second sale."""
	from helcim_integration.api.state import DECLINED, map_helcim_status

	if doc.transaction_type != PURCHASE:
		mapped = map_helcim_status(payload.get("status"))
		is_draft_return = bool(invoice is not None and int(getattr(invoice, "is_return", 0) or 0) == 1 and int(getattr(invoice, "docstatus", 0) or 0) == 0)
		if mapped == APPROVED:
			return ApplyDecision(
				new_status=APPROVED,
				apply_payment=is_draft_return,
				message="Helcim approved the refund.",
			)
		if mapped == DECLINED:
			return ApplyDecision(new_status=DECLINED, message="Helcim declined the refund.")
		if mapped == CANCELLED:
			return ApplyDecision(new_status=CANCELLED, message="The reader cancelled the refund.")
		return ApplyDecision(new_status=doc.status, message="Waiting for the refund result.")

	others = [
		row
		for row in _transactions_for_invoice(doc.invoice_doctype, doc.invoice)
		if row.get("name") != doc.name
	]
	docstatus = int(getattr(invoice, "docstatus", 0) or 0) if invoice else 0
	return decide_poll_update(
		current_status=doc.status,
		helcim_status=payload.get("status"),
		invoice_docstatus=docstatus,
		payment_already_applied=_payment_already_applied(invoice, doc) if invoice else False,
		other_attempts=others,
	)


def apply_card_payload(transaction_name: str, payload: dict, webhook_id: str | None = None):
	"""Trust a card-transaction record fetched from Helcim, not the webhook body."""
	doc = frappe.get_doc("Helcim Transaction", transaction_name)
	remote_id = str(payload.get("transactionId") or "")
	if doc.transaction_id and remote_id and str(doc.transaction_id) != remote_id:
		# A different Helcim transaction (for example the refund of this sale)
		# must never overwrite the record of this one.
		raise frappe.ValidationError(
			f"Helcim transaction {remote_id} does not belong to {doc.name} "
			f"(already linked to {doc.transaction_id})."
		)
	requested_amount = doc.amount
	fields = _save_remote_fields(doc, payload, webhook_id)
	amount_mismatch = fields.get("amount") is not None and not amounts_equal(fields["amount"], doc.amount)
	if amount_mismatch:
		# Record what Helcim actually processed so totals and refunds use the real
		# number, but never apply it to the invoice automatically.
		doc.amount = flt(fields["amount"])

	invoice = None
	if doc.invoice_doctype and doc.invoice:
		try:
			invoice = _load_invoice(doc.invoice_doctype, doc.invoice)
		except (frappe.DoesNotExistError, frappe.PermissionError, frappe.ValidationError):
			invoice = None
	decision = _decision_for_payload(doc, payload, invoice)
	if amount_mismatch:
		decision.apply_payment = False
		mismatch_note = (
			f"Helcim processed {flt(fields['amount']):.2f}, not the {flt(requested_amount):.2f} we sent. "
			"Nothing was applied to the invoice. A manager needs to reconcile it."
		)
		if decision.new_status == APPROVED:
			decision.message = mismatch_note
			if doc.transaction_type == PURCHASE:
				decision.orphan = True
	doc.status = decision.new_status
	doc.rechecked = 1
	doc.last_polled_at = now()
	if decision.late_approval:
		doc.late_approval = 1
	if decision.orphan:
		doc.orphan_approval = 1
		doc.reconciliation_status = "Orphan On Helcim"
	if amount_mismatch:
		doc.reconciliation_status = "Amount Mismatch"
	if decision.message:
		doc.error_message = (
			decision.message if decision.new_status != APPROVED or decision.orphan or decision.hold or amount_mismatch else ""
		)
	if decision.new_status == APPROVED and not doc.approved_at:
		doc.approved_at = now()
	if doc.transaction_type == REFUND and decision.new_status == APPROVED:
		doc.status = "Refunded"
		_mark_original_refunded(doc)
	if doc.transaction_type == REVERSE and decision.new_status == APPROVED:
		doc.status = "Reversed"
		_mark_original_reversed(doc)
	doc.save(ignore_permissions=True)
	if decision.apply_payment and invoice is not None and int(getattr(invoice, "docstatus", 0) or 0) == 0:
		if doc.transaction_type == PURCHASE and doc.status == APPROVED:
			_apply_payment_row(invoice, doc)
		elif doc.transaction_type in {REFUND, REVERSE} and to_cents(doc.amount) > 0:
			_apply_refund_row(invoice, doc)
	frappe.db.commit()
	_publish(doc, decision.message or doc.status)
	return doc


def _mark_original_refunded(refund_doc) -> None:
	if not refund_doc.original_transaction:
		return
	original = frappe.get_doc("Helcim Transaction", refund_doc.original_transaction)
	children = [row for row in _child_returns(original.name) if row.get("name") != refund_doc.name]
	children.append(_as_row(refund_doc))
	remaining = refundable_cents(original.amount, children)
	if remaining <= 0:
		original.status = "Refunded"
		original.save(ignore_permissions=True)


def _mark_original_reversed(reverse_doc) -> None:
	if not reverse_doc.original_transaction:
		return
	original = frappe.get_doc("Helcim Transaction", reverse_doc.original_transaction)
	original.status = "Reversed"
	if reverse_doc.invoice == original.invoice:
		# Voided with no return behind it, so the sale itself still has to be cancelled.
		original.reconciliation_status = "Needs Review"
	original.save(ignore_permissions=True)


def _as_row(doc) -> dict:
	return {
		"name": doc.name,
		"transaction_type": doc.transaction_type,
		"status": doc.status,
		"amount": doc.amount,
	}


def _child_returns(original_name: str) -> list[dict]:
	return frappe.get_all(
		"Helcim Transaction",
		filters={"original_transaction": original_name},
		fields=["name", "transaction_type", "status", "amount", "idempotency_key", "creation"],
		limit=50,
	)


def _apply_refund_row(inv, doc) -> None:
	"""Put the refund on the return as a negative Helcim line once the reader or API approves it."""
	mode = frappe.db.get_single_value("Helcim Settings", "mode_of_payment")
	if not mode or not int(getattr(inv, "is_return", 0) or 0):
		return
	target = None
	for row in inv.get("payments") or []:
		if row.get("mode_of_payment") == mode:
			target = row
			break
	if target is None:
		target = inv.append("payments", {"mode_of_payment": mode, "amount": 0})
	target.amount = -abs(flt(doc.amount))
	target.reference_no = str(doc.transaction_id or "")
	_set_optional_payment_fields(target, doc)
	inv.save(ignore_permissions=True)


def _set_optional_payment_fields(target, doc) -> None:
	"""Custom fields are added on migrate. reference_no is the standard link if they are missing."""
	meta = None
	get_meta = getattr(frappe, "get_meta", None)
	if get_meta:
		try:
			meta = get_meta("Sales Invoice Payment")
		except (AttributeError, frappe.DoesNotExistError, frappe.ValidationError):
			meta = None

	def allowed(fieldname: str) -> bool:
		if meta is None:
			return True
		return bool(meta.has_field(fieldname))

	if allowed("helcim_transaction"):
		target.helcim_transaction = doc.name
	if doc.card_type and allowed("helcim_card_type"):
		target.helcim_card_type = doc.card_type


def sync_transaction(transaction_name: str, *, force: bool = False):
	"""Poll Helcim for one local row. Pending and Timed Out rows are eligible."""
	doc = frappe.get_doc("Helcim Transaction", transaction_name)
	if doc.status not in {PENDING, TIMED_OUT} and not force:
		return doc
	if _is_unconfirmed_api_return(doc):
		# A Payment API refund or void carries no invoiceNumber, so it cannot be
		# found by polling. Leave it Pending: timing it out would let a retry use
		# a new idempotency key and refund the customer twice.
		return doc
	settings = _settings()
	client = get_client(settings)
	doc.last_polled_at = now()
	remote = None
	try:
		if doc.transaction_id:
			response = client.get_card_transaction(doc.transaction_id)
			remote = response.data if isinstance(response.data, dict) else None
		else:
			response = client.list_card_transactions(invoice_number=doc.invoice_number)
			remote = pick_transaction(
				extract_transactions(response.data),
				invoice_number=doc.invoice_number,
				amount=doc.amount,
			)
	except HelcimError as exc:
		doc.error_message = str(exc)[:500]
		doc.save(ignore_permissions=True)
		frappe.db.commit()
		return doc

	if remote:
		return apply_card_payload(doc.name, remote)

	age = time_diff_in_seconds(now(), get_datetime(doc.creation))
	if decide_timeout(
		current_status=doc.status,
		age_seconds=age,
		timeout_seconds=terminal_timeout(settings.timeout_seconds),
		helcim_has_result=False,
	):
		doc.status = TIMED_OUT
		doc.timed_out_at = now()
		doc.error_message = (
			"No result arrived from the reader before the timeout. "
			"Recheck before charging again. The reader may still approve this attempt."
		)
	if force:
		doc.rechecked = 1
	doc.save(ignore_permissions=True)
	frappe.db.commit()
	_publish(doc, doc.error_message or doc.status)
	return doc


def _is_unconfirmed_api_return(doc) -> bool:
	return (
		doc.transaction_type in {REFUND, REVERSE}
		and bool(doc.idempotency_key)
		and not doc.transaction_id
		and doc.status == PENDING
	)


def apply_terminal_cancel(payload: dict, webhook_id: str | None = None):
	"""Mark the matching attempt Cancelled. Do not clear an approval that already landed."""
	from helcim_integration.api.state import (
		terminal_cancel_device_code,
		terminal_cancel_invoice_number,
	)

	invoice_number = terminal_cancel_invoice_number(payload)
	device_code = terminal_cancel_device_code(payload)
	doc = _find_by_invoice_number(invoice_number) if invoice_number else None
	if doc is None and device_code:
		pending = frappe.get_all(
			"Helcim Transaction",
			filters={"device_code": device_code, "status": PENDING},
			fields=["name"],
			limit=2,
		)
		if len(pending) == 1:
			doc = frappe.get_doc("Helcim Transaction", pending[0].name)
	if doc is None:
		return None
	if doc.status in {APPROVED, "Refunded", "Reversed"}:
		return doc
	doc.status = CANCELLED
	doc.error_message = "The customer cancelled on the reader, or the reader lost the connection."
	doc.raw_response = redact_payload(payload)
	doc.rechecked = 1
	if webhook_id and not doc.webhook_id:
		doc.webhook_id = webhook_id
	doc.save(ignore_permissions=True)
	frappe.db.commit()
	_publish(doc, doc.error_message)
	return doc


@frappe.whitelist()
def test_connection() -> dict:
	"""``GET /connection-test`` with the token for the current mode."""
	_require_login()
	if not (_roles() & REFUND_ROLES):
		frappe.throw("Only a manager can test the Helcim connection.", frappe.PermissionError)
	settings = _settings()
	try:
		response = get_client(settings).connection_test()
	except HelcimError as exc:
		frappe.throw(str(exc))
	message = ""
	if isinstance(response.data, dict):
		message = str(response.data.get("message") or "")
	return {"ok": response.status_code == 200, "message": message or "Connected", "test_mode": bool(settings.test_mode)}


@frappe.whitelist()
def ping_terminal(terminal: str) -> dict:
	"""``GET /devices/{code}/ping``. 202 shows a message on the reader."""
	_require_login()
	term = frappe.get_doc("Helcim Terminal", terminal)
	_assert_can_use_profile(term.pos_profile)
	_settings()
	try:
		response = get_client().ping_device(term.device_code)
	except HelcimError as exc:
		frappe.throw(str(exc))
	return {
		"ok": response.status_code in {200, 202},
		"http_status": response.status_code,
		"device_code": term.device_code,
		"nickname": term.nickname,
	}


@frappe.whitelist()
def get_pos_context(pos_invoice: str, invoice_doctype: str = "POS Invoice") -> dict:
	"""Tell the POS page which mode, terminals, and open attempt to show. No secrets."""
	_require_login()
	settings = _settings(required=False)
	message = not_set_up_message(settings)
	if message:
		# The page answers with this when the cashier picks the Helcim line.
		return {
			"enabled": False,
			"mode_of_payment": settings.mode_of_payment if settings else None,
			"message": message,
		}
	inv = _load_invoice(invoice_doctype, pos_invoice)
	_assert_can_charge(inv)
	terminals = _terminals_for_profile(getattr(inv, "pos_profile", None) or "")
	attempts = _transactions_for_invoice(inv.doctype, inv.name)
	latest = attempts[-1] if attempts else None
	return {
		"enabled": True,
		"mode_of_payment": settings.mode_of_payment,
		"currency": settings.currency or getattr(inv, "currency", None) or "CAD",
		"timeout_seconds": terminal_timeout(settings.timeout_seconds),
		"terminals": [
			{
				"name": row.name if hasattr(row, "name") else row.get("name"),
				"nickname": row.nickname if hasattr(row, "nickname") else row.get("nickname"),
				"device_code": row.device_code if hasattr(row, "device_code") else row.get("device_code"),
				"is_default": row.is_default if hasattr(row, "is_default") else row.get("is_default"),
				"is_active": row.is_active if hasattr(row, "is_active") else row.get("is_active"),
			}
			for row in terminals
			if (row.is_active if hasattr(row, "is_active") else row.get("is_active"))
		],
		"latest": latest,
		"refund": _refund_context(inv),
	}


def _amount_to_pay(inv) -> float:
	return flt(getattr(inv, "rounded_total", 0)) or flt(getattr(inv, "grand_total", 0))


def _refundable_purchase(inv):
	"""The card payment behind a return, and how much of it is left to refund."""
	if not int(getattr(inv, "is_return", 0) or 0) or not getattr(inv, "return_against", None):
		return None, 0
	for row in _transactions_for_invoice(inv.doctype, inv.return_against):
		if row.get("transaction_type") == PURCHASE and row.get("status") in {APPROVED, "Refunded"}:
			remaining = refundable_cents(row.get("amount"), _child_returns(row.get("name")))
			if remaining > 0:
				return row, remaining
	return None, 0


def _refund_context(inv) -> dict | None:
	purchase, remaining = _refundable_purchase(inv)
	if not purchase:
		return None
	return {
		"amount": remaining / 100,
		"card_type": purchase.get("card_type"),
		"on_reader": is_debit_card(purchase.get("card_type")),
		"allowed": _can_refund(),
	}


@frappe.whitelist()
def refund_return(pos_invoice: str, amount: Any, terminal: str | None = None, invoice_doctype: str = "POS Invoice") -> dict:
	"""Refund the card behind a draft return. A full amount in an open batch is a void."""
	_require_refund_role()
	inv = _load_invoice(invoice_doctype, pos_invoice)
	_assert_can_charge(inv)
	settings = _settings()
	_assert_invoice_ready(inv, settings)
	_lock_row(inv.doctype, inv.name)
	if any(row.get("status") in {PENDING, "Refunded", "Reversed"} for row in _transactions_for_invoice(inv.doctype, inv.name)):
		frappe.throw("This return already has a card refund. Recheck it instead of sending another one.")
	purchase, remaining = _refundable_purchase(inv)
	if not purchase:
		frappe.throw("The original sale has no Helcim card payment left to refund.")
	cents = to_cents(amount)
	if cents > abs(to_cents(_amount_to_pay(inv))):
		frappe.throw("The refund is more than this return.")
	if cents == remaining == to_cents(purchase.get("amount")) and _batch_closed(frappe.get_doc("Helcim Transaction", purchase["name"])) is False:
		return reverse_transaction(purchase["name"], invoice=inv.name, invoice_doctype=inv.doctype)
	return refund_transaction(
		purchase["name"], amount=amount, invoice=inv.name, invoice_doctype=inv.doctype, terminal=terminal
	)


@frappe.whitelist()
def start_purchase(pos_invoice: str, amount: Any, terminal: str | None = None, invoice_doctype: str = "POS Invoice") -> dict:
	"""Send one card-present purchase to the reader mapped to this POS Profile."""
	settings = _settings()
	inv = _load_invoice(invoice_doctype, pos_invoice)
	_assert_can_charge(inv)
	_assert_invoice_ready(inv, settings)
	if int(getattr(inv, "is_return", 0) or 0):
		frappe.throw("This is a return. Refund the card instead of charging it.")
	charge = money(amount)
	total = _amount_to_pay(inv)
	if total and to_cents(charge) > to_cents(total):
		frappe.throw(f"The charge ({charge:.2f}) is more than the sale ({total:.2f}).")
	try:
		term = choose_terminal(_terminals_for_profile(getattr(inv, "pos_profile", None) or ""), terminal)
	except ValueError as exc:
		frappe.throw(str(exc))
	device_code = term.get("device_code")
	# Lock the reader and the invoice until the Pending row is committed, so a
	# double-click or a second till has to wait here.
	# NOTE (review): Frappe web requests run at MariaDB's default REPEATABLE READ,
	# and the plain SELECTs below read from the snapshot taken at the start of the
	# request, not from what the first request just committed. The lock alone
	# therefore does not make the "already pending" check race-free. The real
	# guards are (a) the unique, required invoice_number on Helcim Transaction:
	# a second start for the same invoice computes the same number and its insert
	# fails before Helcim is called, and (b) Helcim refusing a second purchase on
	# a busy reader (409, handled in _finish_start_error). If a second till on the
	# same reader ever double-sends, make these re-reads locking (SELECT ... FOR UPDATE).
	_lock_row("Helcim Terminal", term.get("name"))
	_lock_row(inv.doctype, inv.name)
	attempts = _transactions_for_invoice(inv.doctype, inv.name)
	try:
		assert_can_start_purchase(attempts, device_has_pending=_device_has_pending(device_code), amount=charge)
	except ValueError as exc:
		frappe.throw(str(exc))

	# Recheck timed-out attempts inside assert_can_start_purchase only checks the flag.
	# Callers must hit recheck_transaction first; the flag is what makes a retry legal.
	invoice_number = _next_invoice_number(inv.name, attempts)
	doc = frappe.get_doc(
		{
			"doctype": "Helcim Transaction",
			"status": PENDING,
			"transaction_type": PURCHASE,
			"amount": charge,
			"currency": getattr(inv, "currency", None) or settings.currency or "CAD",
			"invoice_number": invoice_number,
			"device_code": device_code,
			"pos_profile": getattr(inv, "pos_profile", None),
			"invoice_doctype": inv.doctype,
			"invoice": inv.name,
			"company": getattr(inv, "company", None),
			"customer": getattr(inv, "customer", None),
			"ip_address": _request_ip(),
		}
	)
	doc.insert(ignore_permissions=True)
	# Persist Pending before the HTTP call so a worker timeout can still be reconciled.
	frappe.db.commit()

	try:
		response = get_client(settings).start_purchase(
			device_code,
			currency=doc.currency,
			transaction_amount=charge,
			invoice_number=invoice_number,
			customer_code=getattr(inv, "customer", None),
		)
	except HelcimError as exc:
		return _finish_start_error(doc, exc)

	if response.status_code not in {200, 202}:
		return _finish_start_error(doc, HelcimAPIError(f"Helcim returned HTTP {response.status_code}.", status_code=response.status_code))

	# 202 (and an unexpected 200) only means the reader was told. Do not mark Approved here.
	if response.data:
		doc.raw_response = redact_payload(response.data)
	doc.error_message = ""
	doc.save(ignore_permissions=True)
	frappe.db.commit()
	return _status_payload(
		doc,
		http_status=response.status_code,
		message="Waiting for the customer on the reader.",
	)


def _request_definitely_failed(exc: HelcimError) -> bool:
	"""True when Helcim certainly did not act on the request.

	A plain ``HelcimError`` is raised before anything is sent (bad device code,
	missing token). A 4xx answer means Helcim refused the request, except 408,
	which is a timeout. Network errors and 5xx might have reached the reader.
	"""
	if not isinstance(exc, HelcimAPIError):
		return True
	status_code = exc.status_code
	return status_code is not None and 400 <= int(status_code) < 500 and int(status_code) != 408


def _finish_start_error(doc, exc: HelcimError) -> dict:
	"""A refused request did not start a payment. Network and 5xx errors might have."""
	doc.error_message = str(exc)[:500]
	if _request_definitely_failed(exc):
		doc.status = CANCELLED
		doc.rechecked = 1
		doc.save(ignore_permissions=True)
		frappe.db.commit()
		frappe.throw(str(exc))
	doc.save(ignore_permissions=True)
	frappe.db.commit()
	return _status_payload(doc, uncertain=True, message=str(exc))


@frappe.whitelist()
def get_status(transaction: str) -> dict:
	"""POS poll. Also advances Pending rows by asking Helcim."""
	_require_login()
	doc = frappe.get_doc("Helcim Transaction", transaction)
	_assert_can_view_transaction(doc)
	if doc.status in {PENDING, TIMED_OUT}:
		doc = sync_transaction(doc.name)
	return _status_payload(doc)


@frappe.whitelist()
def recheck_transaction(transaction: str) -> dict:
	"""Force a Helcim lookup. Required after Timed Out before a new charge is allowed."""
	_require_login()
	_assert_can_view_transaction(frappe.get_doc("Helcim Transaction", transaction))
	doc = sync_transaction(transaction, force=True)
	return _status_payload(doc)


@frappe.whitelist()
def refund_transaction(original_transaction: str, amount: Any = None, invoice: str | None = None, invoice_doctype: str = "POS Invoice", terminal: str | None = None) -> dict:
	"""Refund a captured sale. Debit (DB / IN) is sent to the reader. Credit uses the Payment API."""
	_require_refund_role()
	original = frappe.get_doc("Helcim Transaction", original_transaction)
	if original.transaction_type != PURCHASE or original.status not in {APPROVED, "Refunded"}:
		frappe.throw("Only an approved Helcim purchase can be refunded.")
	if not original.transaction_id:
		frappe.throw("This purchase has no Helcim transaction id yet.")
	_lock_row("Helcim Transaction", original.name)
	children = _child_returns(original.name)
	remaining = refundable_cents(original.amount, children)
	refund_amount = money(amount) if amount not in (None, "") else money(remaining / 100)
	_assert_no_unconfirmed_return(children, reuse_amount=refund_amount)
	if to_cents(refund_amount) <= 0 or to_cents(refund_amount) > remaining:
		frappe.throw("Refund amount must be greater than zero and no more than the amount still refundable.")

	target = _return_target(original, invoice, invoice_doctype)
	settings = _settings()
	full = to_cents(refund_amount) == to_cents(original.amount) and remaining == to_cents(original.amount)
	batch_closed = _batch_closed(original)
	plan = plan_card_return(card_type=original.card_type, is_full_amount=full, batch_closed=batch_closed)
	if plan == "reverse":
		frappe.throw("This sale is still in an open batch. Reverse it instead of refunding it.")
	if plan == "unknown":
		frappe.throw("Helcim did not say whether the batch is open. Recheck the card batch before refunding.")
	if plan == "debit_wait":
		frappe.throw(
			"This Interac debit sale is still in an open Helcim batch. Helcim only refunds debit on the "
			"reader after the batch closes. Reverse the full amount now, or refund after the batch closes."
		)
	if plan == "debit_refund":
		return _start_debit_refund(original, target, refund_amount, terminal, settings)
	return _start_credit_refund(original, target, refund_amount, children, settings)


def _batch_closed(original) -> bool | None:
	if not original.card_batch_id:
		return None
	try:
		response = get_client().get_card_batch(original.card_batch_id)
	except HelcimError as exc:
		frappe.throw(str(exc))
	return batch_is_closed(response.data)


def _return_target(original, invoice: str | None, invoice_doctype: str):
	if invoice:
		return _load_invoice(invoice_doctype, invoice)
	return _load_invoice(original.invoice_doctype, original.invoice)


def _start_credit_refund(original, target, refund_amount, children, settings) -> dict:
	reusable = find_reusable_refund(
		[row for row in children if _within_idempotency_window(row)],
		amount=refund_amount,
	)
	if reusable:
		doc = frappe.get_doc("Helcim Transaction", reusable["name"])
	else:
		from helcim_integration.api.client import generate_idempotency_key

		# Not on a reader: no device_code, so it never blocks a terminal.
		doc = _insert_return_row(
			original,
			target,
			refund_amount,
			REFUND,
			idempotency_key=generate_idempotency_key(),
			device_code=None,
		)
	try:
		response = get_client(settings).refund(
			original_transaction_id=original.transaction_id,
			amount=refund_amount,
			ip_address=original.ip_address or _request_ip(),
			idempotency_key=doc.idempotency_key,
		)
	except HelcimError as exc:
		_finish_api_return_error(doc, exc)
	payload = dict(response.data or {})
	# A 200 from the Payment API with no status still means Helcim accepted the refund.
	payload.setdefault("status", "APPROVED")
	payload.setdefault("amount", refund_amount)
	apply_card_payload(doc.name, payload)
	doc = frappe.get_doc("Helcim Transaction", doc.name)
	return _status_payload(doc, message="Credit refund sent to Helcim.")


def _start_debit_refund(original, target, refund_amount, terminal, settings) -> dict:
	profile = getattr(target, "pos_profile", None) or original.pos_profile
	try:
		term = choose_terminal(_terminals_for_profile(profile or ""), terminal)
	except ValueError as exc:
		frappe.throw(str(exc))
	device_code = term.get("device_code")
	_lock_row("Helcim Terminal", term.get("name"))
	if _device_has_pending(device_code):
		frappe.throw("That terminal already has a payment in progress.")
	attempts = _transactions_for_invoice(target.doctype, target.name)
	invoice_number = _next_invoice_number(target.name, attempts)
	doc = _insert_return_row(
		original,
		target,
		refund_amount,
		REFUND,
		idempotency_key=None,
		device_code=device_code,
		invoice_number=invoice_number,
	)
	try:
		response = get_client(settings).start_debit_refund(
			device_code,
			transaction_amount=refund_amount,
			original_transaction_id=original.transaction_id,
			invoice_number=invoice_number,
			currency=original.currency or "CAD",
		)
	except HelcimError as exc:
		return _finish_start_error(doc, exc)
	if response.data:
		doc.raw_response = redact_payload(response.data)
		doc.save(ignore_permissions=True)
		frappe.db.commit()
	return _status_payload(
		doc,
		http_status=response.status_code,
		message="Ask the customer to tap or insert the original debit card.",
	)


IDEMPOTENCY_WINDOW_SECONDS = 4 * 60  # Helcim keeps a key for five minutes.


def _within_idempotency_window(row: dict) -> bool:
	created = row.get("creation")
	if not created:
		return False
	return time_diff_in_seconds(now(), get_datetime(created)) < IDEMPOTENCY_WINDOW_SECONDS


def _assert_no_unconfirmed_return(children: list[dict], *, reuse_amount=None) -> None:
	"""Refuse a new refund or void while an earlier one has an unknown result.

	A credit refund for the same amount inside the idempotency window is
	resent with the same key, which Helcim replays safely. Anything else could
	refund the customer a second time.
	"""
	for row in children:
		if row.get("transaction_type") not in {REFUND, REVERSE} or row.get("status") != PENDING:
			continue
		if (
			reuse_amount is not None
			and row.get("transaction_type") == REFUND
			and row.get("idempotency_key")
			and amounts_equal(row.get("amount"), reuse_amount)
			and _within_idempotency_window(row)
		):
			continue
		frappe.throw(
			f"Helcim Transaction {row.get('name')} is a refund or void whose result is not known. "
			"Check it in Helcim and set its status before sending another one."
		)


def _finish_api_return_error(doc, exc: HelcimError) -> None:
	"""Close a refused refund or void. Leave an uncertain one Pending for a manager."""
	doc.error_message = str(exc)[:500]
	if _request_definitely_failed(exc):
		doc.status = CANCELLED
		doc.rechecked = 1
	doc.save(ignore_permissions=True)
	frappe.db.commit()
	frappe.throw(str(exc))


def _insert_return_row(original, target, refund_amount, transaction_type, *, idempotency_key, device_code, invoice_number=None):
	if not invoice_number:
		attempts = _transactions_for_invoice(target.doctype, target.name)
		invoice_number = _next_invoice_number(target.name, attempts)
	doc = frappe.get_doc(
		{
			"doctype": "Helcim Transaction",
			"status": PENDING,
			"transaction_type": transaction_type,
			"amount": money(refund_amount),
			"currency": original.currency or "CAD",
			"invoice_number": invoice_number,
			"device_code": device_code,
			"pos_profile": getattr(target, "pos_profile", None) or original.pos_profile,
			"invoice_doctype": target.doctype,
			"invoice": target.name,
			"company": getattr(target, "company", None) or original.company,
			"original_transaction": original.name,
			"card_type": original.card_type,
			"idempotency_key": idempotency_key,
			"ip_address": original.ip_address or _request_ip(),
		}
	)
	doc.insert(ignore_permissions=True)
	frappe.db.commit()
	return doc


@frappe.whitelist()
def reverse_transaction(original_transaction: str, invoice: str | None = None, invoice_doctype: str = "POS Invoice") -> dict:
	"""Void the full purchase while its Helcim batch is still open."""
	_require_refund_role()
	original = frappe.get_doc("Helcim Transaction", original_transaction)
	if original.transaction_type != PURCHASE or original.status != APPROVED:
		frappe.throw("Only an approved purchase that has not already been reversed can be voided.")
	if not original.transaction_id:
		frappe.throw("This purchase has no Helcim transaction id yet.")
	_lock_row("Helcim Transaction", original.name)
	children = _child_returns(original.name)
	_assert_no_unconfirmed_return(children)
	remaining = refundable_cents(original.amount, children)
	if remaining != to_cents(original.amount):
		frappe.throw("A partial refund is already recorded. Reverse is only for the full original amount.")
	closed = _batch_closed(original)
	if closed is True:
		frappe.throw("The Helcim batch is already closed. Refund this payment instead of reversing it.")
	if closed is None:
		frappe.throw("Helcim did not say whether the batch is open. Recheck the card batch before reversing.")
	target = _return_target(original, invoice, invoice_doctype)
	from helcim_integration.api.client import generate_idempotency_key

	doc = _insert_return_row(
		original,
		target,
		original.amount,
		REVERSE,
		idempotency_key=generate_idempotency_key(),
		device_code=None,
	)
	try:
		response = get_client().reverse(
			card_transaction_id=original.transaction_id,
			ip_address=original.ip_address or _request_ip(),
			idempotency_key=doc.idempotency_key,
		)
	except HelcimError as exc:
		_finish_api_return_error(doc, exc)
	if isinstance(response.data, dict) and response.data:
		apply_card_payload(doc.name, {**response.data, "status": response.data.get("status") or "APPROVED"})
	else:
		doc.status = "Reversed"
		doc.save(ignore_permissions=True)
		_mark_original_reversed(doc)
		frappe.db.commit()
	doc = frappe.get_doc("Helcim Transaction", doc.name)
	if doc.status != "Reversed":
		return _status_payload(doc, message=doc.error_message or f"Helcim did not void the payment ({doc.status}).")
	return _status_payload(doc, message="Helcim voided the full amount. Cancel the invoice if it is still submitted.")
