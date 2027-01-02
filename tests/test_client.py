"""Helcim HTTP client tests. No network and no Frappe."""

import json

import pytest

from helcim_integration.api.client import (
	PROD_BASE_URL,
	HelcimAPIError,
	HelcimClient,
	HelcimError,
	generate_idempotency_key,
	validate_idempotency_key,
)


class Response:
	def __init__(self, status, body="", headers=None):
		self.status_code = status
		self.text = body if isinstance(body, str) else json.dumps(body)
		self.headers = headers or {}


class Session:
	def __init__(self, responses):
		self.responses = list(responses)
		self.calls = []

	def request(self, method, url, headers=None, json=None, params=None, timeout=None):
		self.calls.append(
			{"method": method, "url": url, "headers": headers, "json": json, "params": params, "timeout": timeout}
		)
		response = self.responses.pop(0)
		if isinstance(response, Exception):
			raise response
		return response


TOKEN = "test-token-not-real"


def client(responses, test_mode=False):
	session = Session(responses)
	return HelcimClient(TOKEN, test_mode=test_mode, timeout=15, session=session), session


def test_auth_header_and_production_host():
	api, session = client([Response(200, {"message": "Connected Successfully"})])
	response = api.connection_test()
	call = session.calls[0]
	assert call["method"] == "GET"
	assert call["url"] == f"{PROD_BASE_URL}/connection-test"
	assert call["headers"]["api-token"] == TOKEN
	assert call["headers"]["accept"] == "application/json"
	assert "idempotency-key" not in call["headers"]
	assert TOKEN not in call["url"]
	assert response.data["message"] == "Connected Successfully"


def test_test_accounts_use_the_public_host():
	api, session = client([Response(200, {"message": "ok"})], test_mode=True)
	api.connection_test()
	assert session.calls[0]["url"].startswith("https://api.helcim.com/v2")


def test_missing_token_is_rejected():
	with pytest.raises(HelcimError):
		HelcimClient("  ")


@pytest.mark.parametrize(
	("status", "snippet"),
	[(403, "permission"), (404, "could not find"), (409, "Paired mode"), (500, "server error")],
)
def test_documented_http_errors(status, snippet):
	api, _session = client([Response(status, {"errors": [f"status {status} {TOKEN}"]})])
	with pytest.raises(HelcimAPIError) as caught:
		api.ping_device("AB12")
	assert caught.value.status_code == status
	assert snippet.lower() in str(caught.value).lower()
	assert TOKEN not in str(caught.value)


def test_purchase_ping_and_no_idempotency_header():
	api, session = client([Response(202, ""), Response(202, "")])
	purchase = api.start_purchase(
		"AB12",
		currency="CAD",
		transaction_amount="12.5",
		invoice_number="PSINV00042-A1",
		customer_code="Walk In",
	)
	assert purchase.status_code == 202
	assert purchase.data is None
	sent = session.calls[0]
	assert sent["url"] == f"{PROD_BASE_URL}/devices/AB12/payment/purchase"
	assert sent["json"]["currency"] == "CAD"
	assert sent["json"]["transactionAmount"] == 12.5
	assert sent["json"]["invoiceNumber"] == "PSINV00042-A1"
	assert sent["json"]["customerCode"] == "WalkIn"
	assert "idempotency-key" not in sent["headers"]
	api.ping_device("AB12")
	assert session.calls[1]["url"].endswith("/devices/AB12/ping")
	assert "idempotency-key" not in session.calls[1]["headers"]


def test_poll_by_invoice_number_and_by_id():
	api, session = client([Response(200, [{"transactionId": 10}]), Response(200, {"transactionId": 10})])
	api.list_card_transactions(invoice_number="PSINV00042-A1")
	api.get_card_transaction("10")
	assert session.calls[0]["params"]["invoiceNumber"] == "PSINV00042-A1"
	assert session.calls[1]["url"].endswith("/card-transactions/10")


def test_idempotency_key_rules():
	assert validate_idempotency_key("a" * 25)
	assert validate_idempotency_key("b" * 36)
	assert validate_idempotency_key("abc_def-0123456789ABCDEFG")
	generated = generate_idempotency_key()
	assert validate_idempotency_key(generated)
	for bad in ("", "short-key", "a" * 24, "a" * 37, "has space and more than enough chars"):
		with pytest.raises(HelcimError):
			validate_idempotency_key(bad)


def test_refund_and_reverse_require_and_send_idempotency_key():
	api, session = client([Response(200, {"status": "APPROVED"}), Response(200, {"status": "APPROVED"})])
	key = generate_idempotency_key()
	with pytest.raises(HelcimError):
		api.refund(original_transaction_id="198763", amount=10, ip_address="203.0.113.10", idempotency_key="")
	api.refund(original_transaction_id="198763", amount="10.00", ip_address="203.0.113.10", idempotency_key=key)
	api.reverse(card_transaction_id="198763", ip_address="203.0.113.10", idempotency_key=key)
	refund_call, reverse_call = session.calls
	assert refund_call["url"].endswith("/payment/refund")
	assert refund_call["headers"]["idempotency-key"] == key
	assert refund_call["json"] == {"originalTransactionId": 198763, "amount": 10.0, "ipAddress": "203.0.113.10"}
	assert reverse_call["url"].endswith("/payment/reverse")
	assert reverse_call["headers"]["idempotency-key"] == key
	assert reverse_call["json"]["cardTransactionId"] == 198763


def test_debit_refund_uses_the_reader_and_skips_idempotency():
	api, session = client([Response(202, "")])
	api.start_debit_refund(
		"AB12",
		transaction_amount=8.5,
		original_transaction_id="198763",
		invoice_number="RET00001-A1",
		currency="CAD",
	)
	call = session.calls[0]
	assert call["url"].endswith("/devices/AB12/payment/refund")
	assert "idempotency-key" not in call["headers"]
	assert call["json"]["originalTransactionId"] == 198763
	assert call["json"]["transactionAmount"] == 8.5
	assert call["json"]["invoiceNumber"] == "RET00001-A1"


def test_device_code_and_path_are_rejected_when_unsafe():
	api, _session = client([])
	with pytest.raises(HelcimError):
		api.ping_device("../x")
	with pytest.raises(HelcimError):
		api.get_card_transaction("10;drop")


def test_helcim_pay_initialize_posts_purchase_amount():
	api, session = client(
		[Response(200, {"checkoutToken": "chk-not-real", "secretToken": "sec-not-real"})]
	)
	response = api.initialize_helcim_pay(amount="1.00", currency="CAD", invoice_number="ACC-PRQ-2026-00001")
	call = session.calls[0]
	assert call["method"] == "POST"
	assert call["url"] == f"{PROD_BASE_URL}/helcim-pay/initialize"
	assert call["headers"]["api-token"] == TOKEN
	assert call["json"] == {
		"paymentType": "purchase",
		"amount": 1.0,
		"currency": "CAD",
		"paymentMethod": "cc",
		"invoiceRequest": {
			"invoiceNumber": "ACC-PRQ-2026-00001",
			"lineItems": [{"description": "Online order", "quantity": 1, "price": 1.0}],
		},
	}
	assert response.data["checkoutToken"] == "chk-not-real"
	assert TOKEN not in call["url"]


def test_timeout_does_not_include_the_token():
	import requests

	api, _session = client([requests.Timeout("timed out")])
	with pytest.raises(HelcimAPIError) as caught:
		api.connection_test()
	assert caught.value.status_code is None
	assert TOKEN not in str(caught.value)
