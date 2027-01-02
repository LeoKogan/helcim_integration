"""Signed Helcim webhooks.

The public URL is ``/terminal-payments/webhook``. Helcim rejects any URL that
contains the word "helcim", so this module is not the path Helcim is given.

``cardTransaction`` carries only an id. After the signature check we fetch
``GET /card-transactions/{id}`` and trust that record. ``terminalCancel``
already includes the invoice number and device code.

Deliveries are deduplicated on ``webhook-id``. A processed id is ignored.
The signed body is kept on the receipt. Helcim gets a 200 once the receipt is
saved, so it will not retry; instead ``retry_receipts`` (run by the minute
sweep) reprocesses deliveries whose job failed or never ran.
"""

from __future__ import annotations

import json

import frappe

from helcim_integration.api.signature import verify_signature, webhook_replay_action


def handle_webhook() -> tuple[int, dict]:
	"""Validate one delivery and queue it. Return ``(http_status, json)``."""
	request = frappe.request
	if request is None:
		return 400, {"ok": False, "message": "No request."}
	if request.method == "GET":
		return 200, {"ok": True, "message": "Terminal payment webhook. Send a signed POST."}
	if request.method != "POST":
		return 405, {"ok": False, "message": "Method not allowed."}

	raw = _raw_body(request)
	webhook_id = _header("webhook-id")
	timestamp = _header("webhook-timestamp")
	signature = _header("webhook-signature")
	verifier = _verifier_token()
	if not verify_signature(
		raw,
		webhook_id=webhook_id,
		webhook_timestamp=timestamp,
		webhook_signature=signature,
		verifier_token=verifier,
	):
		return 401, {"ok": False, "message": "Invalid webhook signature."}

	try:
		payload = json.loads(raw.decode("utf-8") or "{}")
	except (UnicodeDecodeError, json.JSONDecodeError):
		return 400, {"ok": False, "message": "Webhook body is not JSON."}
	if not isinstance(payload, dict):
		return 400, {"ok": False, "message": "Webhook body must be a JSON object."}

	action = _record_receipt(webhook_id, str(payload.get("type") or ""), raw.decode("utf-8"))
	if action == "skip":
		return 200, {"ok": True, "duplicate": True}
	# Save the receipt before queueing, so the job (or the retry sweep) can
	# always find it, and a queue error below cannot undo it.
	frappe.db.commit()

	try:
		frappe.enqueue(
			"helcim_integration.api.webhook.process_event",
			queue="short",
			payload=payload,
			webhook_id=webhook_id,
		)
	except Exception:  # noqa: BLE001 - queue backends raise different errors
		# Redis being down should not drop a signed event. Process it now.
		try:
			process_event(payload=payload, webhook_id=webhook_id)
		except Exception:  # noqa: BLE001 - already recorded as failed on the receipt
			return 500, {"ok": False, "message": "Webhook could not be processed. It will be retried."}
	return 200, {"ok": True}


def process_event(payload: dict | None = None, webhook_id: str | None = None) -> None:
	"""Background job. Failures stay on the receipt as ``failed`` so Helcim's retry can run."""
	payload = payload or {}
	event_type = payload.get("type")
	try:
		if event_type == "terminalCancel":
			from helcim_integration.api.pos import apply_terminal_cancel

			apply_terminal_cancel(payload, webhook_id=webhook_id)
		elif event_type == "cardTransaction":
			_process_card_transaction(payload, webhook_id)
		else:
			_set_receipt(webhook_id, "processed", "Ignored event type.", count_attempt=True)
			frappe.db.commit()
			return
		_set_receipt(webhook_id, "processed", "", count_attempt=True)
		frappe.db.commit()
	except Exception as exc:
		message = str(exc)[:500]
		# The job runner rolls back on error, which would also undo a "failed"
		# mark written in the same transaction. Roll back the partial work now,
		# then save the failure on its own.
		frappe.db.rollback()
		_set_receipt(webhook_id, "failed", message, count_attempt=True)
		frappe.db.commit()
		frappe.log_error(title="Terminal webhook failed", message=message)
		raise


MAX_ATTEMPTS = 10
FAILED_RETRY_SECONDS = 120
STUCK_RECEIVED_SECONDS = 600


def retry_receipts(limit: int = 20) -> None:
	"""Reprocess failed deliveries and ones whose job never ran. Called every minute."""
	from frappe.utils import get_datetime, now_datetime, time_diff_in_seconds

	rows = frappe.get_all(
		"Helcim Webhook Receipt",
		filters={"outcome": ["in", ["failed", "received"]]},
		fields=["name", "outcome", "attempts", "modified", "payload"],
		order_by="modified asc",
		limit=200,
	)
	current = now_datetime()
	done = 0
	for row in rows:
		if done >= limit:
			break
		if int(row.get("attempts") or 0) >= MAX_ATTEMPTS or not row.get("payload"):
			continue
		modified = row.get("modified")
		age = time_diff_in_seconds(current, get_datetime(modified)) if modified else 10**9
		wait = FAILED_RETRY_SECONDS if row.get("outcome") == "failed" else STUCK_RECEIVED_SECONDS
		if age < wait:
			continue
		try:
			payload = json.loads(row.get("payload"))
		except (TypeError, json.JSONDecodeError):
			continue
		done += 1
		try:
			process_event(payload=payload, webhook_id=row.get("name"))
		except Exception:  # noqa: BLE001, S112 - process_event logs it on the receipt and Error Log
			continue


def _process_card_transaction(payload: dict, webhook_id: str | None) -> None:
	from helcim_integration.api.online import apply_remote_payment, find_checkout
	from helcim_integration.api.pos import apply_card_payload

	transaction_id = str(payload.get("id") or "").strip()
	if not transaction_id:
		raise frappe.ValidationError("cardTransaction webhook did not include an id.")
	remote = _fetch_transaction(transaction_id)
	if not remote:
		raise frappe.ValidationError("Helcim did not return the card transaction.")
	local_name = _match_local_row(remote, transaction_id)
	if not local_name and str(remote.get("type") or "purchase").lower() == "purchase":
		checkout = find_checkout(remote)
		if checkout:
			# An online payment. This books it if the shopper's page never came back.
			apply_remote_payment(checkout, remote)
			return
	if not local_name and str(remote.get("type") or "").lower() in {"refund", "reverse"}:
		# Our refund or void row gets its Helcim id when the API call returns,
		# which can be after this webhook. Fail so the retry sweep tries again.
		raise frappe.ValidationError(
			f"Helcim {remote.get('type')} {transaction_id} does not match a Helcim Transaction yet."
		)
	if not local_name:
		# Signed and real, but we never started this attempt. Keep it visible.
		_remember_unknown(remote, webhook_id)
		return
	apply_card_payload(local_name, remote, webhook_id=webhook_id)


def _fetch_transaction(transaction_id: str) -> dict | None:
	"""Read the record with the register's token, and with the online shop's if that one can't."""
	from helcim_integration.api import online, pos
	from helcim_integration.api.client import HelcimError
	from helcim_integration.api.state import extract_transactions

	settings = frappe.get_single("Helcim Settings")
	online_on = int(settings.get("online_enabled") or 0)
	if settings.enabled or not online_on:
		try:
			rows = extract_transactions(pos.get_client().get_card_transaction(transaction_id).data)
			if rows:
				return rows[0]
		except (HelcimError, frappe.ValidationError):
			if not online_on:
				raise
	return online.fetch_transaction(transaction_id) if online_on else None


_REMOTE_TYPE_TO_LOCAL = {"purchase": "Purchase", "refund": "Refund", "reverse": "Reverse"}


def _match_local_row(remote: dict, transaction_id: str) -> str | None:
	"""Find our row for this Helcim transaction.

	The Helcim id is checked first. A refund or void can carry the sale's
	invoiceNumber, so an invoice-number match is only used when that row has no
	Helcim id yet and is the same kind of transaction.
	"""
	remote_id = str(remote.get("transactionId") or transaction_id or "")
	if remote_id:
		name = frappe.db.get_value("Helcim Transaction", {"transaction_id": remote_id}, "name")
		if name:
			return name
	invoice_number = str(remote.get("invoiceNumber") or "")
	if not invoice_number:
		return None
	row = frappe.db.get_value(
		"Helcim Transaction",
		{"invoice_number": invoice_number},
		["name", "transaction_id", "transaction_type"],
		as_dict=True,
	)
	if not row:
		return None
	if row.get("transaction_id") and str(row.get("transaction_id")) != remote_id:
		return None
	expected = _REMOTE_TYPE_TO_LOCAL.get(str(remote.get("type") or "").lower())
	if expected and row.get("transaction_type") and row.get("transaction_type") != expected:
		return None
	return row.get("name")


def _remember_unknown(remote: dict, webhook_id: str | None) -> None:
	"""Store an approved Helcim charge we did not start, without refunding it."""
	from helcim_integration.api.state import (
		APPROVED,
		card_fields_from_payload,
		make_invoice_number,
		map_helcim_status,
		redact_payload,
	)

	if map_helcim_status(remote.get("status")) != APPROVED:
		return
	fields = card_fields_from_payload(remote)
	txn_id = fields.get("transaction_id")
	if txn_id and frappe.db.exists("Helcim Transaction", {"transaction_id": txn_id}):
		return
	invoice_number = str(remote.get("invoiceNumber") or "") or make_invoice_number(
		f"ORPHAN{txn_id or 'X'}", 1, []
	)
	if frappe.db.exists("Helcim Transaction", {"invoice_number": invoice_number}):
		invoice_number = make_invoice_number(f"ORPHAN{txn_id or 'X'}", 2, [invoice_number])
	doc = frappe.get_doc(
		{
			"doctype": "Helcim Transaction",
			"status": APPROVED,
			"transaction_type": "Purchase" if str(remote.get("type") or "purchase").lower() == "purchase" else "Refund",
			"amount": remote.get("amount") or 0,
			"currency": remote.get("currency") or "CAD",
			"invoice_number": invoice_number,
			"transaction_id": txn_id,
			"card_batch_id": fields.get("card_batch_id"),
			"card_type": fields.get("card_type"),
			"card_number_masked": fields.get("card_number_masked"),
			"approval_code": fields.get("approval_code"),
			"webhook_id": webhook_id,
			"orphan_approval": 1,
			"reconciliation_status": "Orphan On Helcim",
			"error_message": "Helcim approved a charge that no register sale or online order started. Do not auto-refund it.",
			"raw_response": redact_payload(remote),
		}
	)
	doc.insert(ignore_permissions=True)


def _record_receipt(webhook_id: str, event_type: str, raw_body: str = "") -> str:
	existing = frappe.db.get_value("Helcim Webhook Receipt", webhook_id, ["name", "outcome"], as_dict=True)
	outcome = existing.get("outcome") if existing else None
	action = webhook_replay_action(outcome)
	if action == "skip":
		return "skip"
	if existing:
		frappe.db.set_value("Helcim Webhook Receipt", webhook_id, {"outcome": "received", "payload": raw_body})
		return action
	doc = frappe.get_doc(
		{
			"doctype": "Helcim Webhook Receipt",
			"webhook_id": webhook_id,
			"event_type": event_type,
			"outcome": "received",
			"attempts": 0,
			"payload": raw_body,
		}
	)
	doc.insert(ignore_permissions=True)
	return action


def _set_receipt(webhook_id: str | None, outcome: str, detail: str, *, count_attempt: bool = False) -> None:
	if not webhook_id or not frappe.db.exists("Helcim Webhook Receipt", webhook_id):
		return
	values = {"outcome": outcome, "detail": (detail or "")[:500]}
	if count_attempt:
		attempts = frappe.db.get_value("Helcim Webhook Receipt", webhook_id, "attempts") or 0
		values["attempts"] = int(attempts) + 1
	frappe.db.set_value("Helcim Webhook Receipt", webhook_id, values)


def _verifier_token() -> str:
	settings = frappe.get_single("Helcim Settings")
	return settings.get_password("webhook_verifier_token") or ""


def _header(name: str) -> str:
	getter = getattr(frappe, "get_request_header", None)
	if getter:
		return getter(name) or ""
	headers = getattr(frappe.request, "headers", {}) or {}
	return headers.get(name) or headers.get(name.title()) or ""


def _raw_body(request) -> bytes:
	data = request.get_data(cache=True, as_text=False)
	if isinstance(data, str):
		return data.encode("utf-8")
	return data or b""
