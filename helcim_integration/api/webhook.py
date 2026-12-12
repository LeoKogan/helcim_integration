"""Signed Helcim webhooks.

The public URL is ``/terminal-payments/webhook``. Helcim rejects any URL that
contains the word "helcim", so this module is not the path Helcim is given.

``cardTransaction`` carries only an id. After the signature check we fetch
``GET /card-transactions/{id}`` and trust that record. ``terminalCancel``
already includes the invoice number and device code.

Deliveries are deduplicated on ``webhook-id``. A failed attempt stays retryable
because Helcim keeps posting for about ten hours. A processed id is ignored.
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

	action = _record_receipt(webhook_id, str(payload.get("type") or ""))
	if action == "skip":
		return 200, {"ok": True, "duplicate": True}

	try:
		frappe.enqueue(
			"helcim_integration.api.webhook.process_event",
			queue="short",
			payload=payload,
			webhook_id=webhook_id,
			enqueue_after_commit=True,
		)
	except Exception:  # noqa: BLE001 - queue backends raise different errors
		# Redis being down should not drop a signed event. Process it now.
		process_event(payload=payload, webhook_id=webhook_id)
	frappe.db.commit()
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
			_set_receipt(webhook_id, "processed", "Ignored event type.")
			return
		_set_receipt(webhook_id, "processed", "")
	except Exception as exc:
		message = str(exc)[:500]
		_set_receipt(webhook_id, "failed", message)
		frappe.log_error(title="Terminal webhook failed", message=message)
		raise


def _process_card_transaction(payload: dict, webhook_id: str | None) -> None:
	from helcim_integration.api.pos import apply_card_payload, get_client
	from helcim_integration.api.state import extract_transactions

	transaction_id = str(payload.get("id") or "").strip()
	if not transaction_id:
		raise frappe.ValidationError("cardTransaction webhook did not include an id.")
	response = get_client().get_card_transaction(transaction_id)
	remote = response.data if isinstance(response.data, dict) else None
	rows = extract_transactions(remote)
	if not rows:
		raise frappe.ValidationError("Helcim did not return the card transaction.")
	remote = rows[0]
	invoice_number = str(remote.get("invoiceNumber") or "")
	local_name = None
	if invoice_number:
		local_name = frappe.db.get_value("Helcim Transaction", {"invoice_number": invoice_number}, "name")
	if not local_name:
		local_name = frappe.db.get_value("Helcim Transaction", {"transaction_id": transaction_id}, "name")
	if not local_name:
		# Signed and real, but we never started this attempt. Keep it visible.
		_remember_unknown(remote, webhook_id)
		return
	apply_card_payload(local_name, remote, webhook_id=webhook_id)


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
			"error_message": "Helcim approved a charge that no POS attempt started. Do not auto-refund it.",
			"raw_response": redact_payload(remote),
		}
	)
	doc.insert(ignore_permissions=True)


def _record_receipt(webhook_id: str, event_type: str) -> str:
	existing = frappe.db.get_value("Helcim Webhook Receipt", webhook_id, ["name", "outcome"], as_dict=True)
	outcome = existing.get("outcome") if existing else None
	action = webhook_replay_action(outcome)
	if action == "skip":
		return "skip"
	if existing:
		frappe.db.set_value("Helcim Webhook Receipt", webhook_id, "outcome", "received")
		return action
	doc = frappe.get_doc(
		{
			"doctype": "Helcim Webhook Receipt",
			"webhook_id": webhook_id,
			"event_type": event_type,
			"outcome": "received",
		}
	)
	doc.insert(ignore_permissions=True)
	return action


def _set_receipt(webhook_id: str | None, outcome: str, detail: str) -> None:
	if not webhook_id or not frappe.db.exists("Helcim Webhook Receipt", webhook_id):
		return
	frappe.db.set_value(
		"Helcim Webhook Receipt",
		webhook_id,
		{"outcome": outcome, "detail": (detail or "")[:500]},
	)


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
