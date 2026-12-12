"""Signed webhook delivery, replay, and terminalCancel with the Frappe stand-in."""

import json

from helcim_integration.api.signature import sign_webhook
from helcim_integration.api.webhook import handle_webhook
from tests.fake_frappe import add_doc, install

TOKEN = "dGVzdC12ZXJpZmllci1rZXk="  # base64, not a live verifier


class Request:
	def __init__(self, method, body, headers):
		self.method = method
		self._body = body
		self.headers = headers

	def get_data(self, cache=True, as_text=False):
		if as_text:
			return self._body.decode()
		return self._body


def _deliver(frappe, body, *, webhook_id="msg_1", timestamp="1716412291", signature=None):
	raw = body if isinstance(body, bytes) else json.dumps(body).encode()
	if signature is None:
		signature = "v1," + sign_webhook(webhook_id, timestamp, raw, TOKEN)
	frappe.request = Request(
		"POST",
		raw,
		{
			"webhook-id": webhook_id,
			"webhook-timestamp": timestamp,
			"webhook-signature": signature,
		},
	)
	return handle_webhook()


def test_invalid_signature_is_rejected_and_replay_is_deduped():
	frappe = install()
	add_doc(
		{
			"doctype": "Helcim Settings",
			"name": "Helcim Settings",
			"enabled": 1,
			"webhook_verifier_token": TOKEN,
		}
	)
	body = {"id": "25764674", "type": "cardTransaction"}
	status, payload = _deliver(frappe, body, signature="v1,not-a-real-signature")
	assert status == 401
	assert frappe.docs == {("Helcim Settings", "Helcim Settings"): frappe.docs[("Helcim Settings", "Helcim Settings")]}

	status, payload = _deliver(frappe, body)
	assert status == 200
	assert payload["ok"] is True
	assert frappe.jobs

	status, payload = _deliver(frappe, body)
	assert status == 200
	assert payload["duplicate"] is True
	assert len(frappe.jobs) == 1


def test_terminal_cancel_clears_only_the_matching_attempt():
	frappe = install()
	add_doc(
		{
			"doctype": "Helcim Settings",
			"name": "Helcim Settings",
			"webhook_verifier_token": TOKEN,
			"enabled": 1,
			"mode_of_payment": "Helcim Card",
		}
	)
	add_doc(
		{
			"doctype": "Helcim Transaction",
			"name": "HCT-000001",
			"status": "Pending",
			"transaction_type": "Purchase",
			"amount": 1,
			"invoice_number": "POS42-A1",
			"device_code": "433S",
			"invoice_doctype": "POS Invoice",
			"invoice": "ACC-PSINV-2026-00042",
			"currency": "CAD",
		}
	)
	body = {
		"type": "terminalCancel",
		"data": {
			"cancelledAt": "2026-01-14T18:38:18Z",
			"currency": "CAD",
			"deviceCode": "433S",
			"invoiceNumber": "POS42-A1",
			"transactionAmount": 1,
		},
	}
	# Process inline the way a failed enqueue would, after the signature check.
	from helcim_integration.api.webhook import process_event

	status, _payload = _deliver(frappe, body, webhook_id="msg_cancel")
	assert status == 200
	job = frappe.jobs[-1]
	process_event(payload=job["payload"], webhook_id=job["webhook_id"])
	doc = frappe.get_doc("Helcim Transaction", "HCT-000001")
	assert doc.status == "Cancelled"
	assert "cancel" in (doc.error_message or "").lower()
