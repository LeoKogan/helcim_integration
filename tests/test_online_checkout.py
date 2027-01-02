"""Online HelcimPay.js checkout. HTTP is mocked. No live charge."""

import json

import pytest

from helcim_integration.api.client import HelcimResponse
from helcim_integration.api.helcim_pay import compute_response_hash
from helcim_integration.api.online import complete_checkout, initialize_checkout
from tests.fake_frappe import add_doc, install

API_TOKEN = "online-api-token-not-real"
SECRET = "secret-token-not-real"
CHECKOUT = "checkout-token-not-real"
PR = "ACC-PRQ-2026-00001"


class StubClient:
	def __init__(self):
		self.calls = []

	def initialize_helcim_pay(self, **kwargs):
		self.calls.append(kwargs)
		return HelcimResponse(
			200,
			{"checkoutToken": CHECKOUT, "secretToken": SECRET},
			"",
			{},
		)


def _txn(**overrides):
	data = {
		"amount": "1.00",
		"currency": "CAD",
		"status": "APPROVED",
		"transactionId": "44158194",
		"type": "purchase",
		"invoiceNumber": PR,
		"cardNumber": "5454545454",
		"cardToken": "card-token-not-real",
	}
	data.update(overrides)
	return data


def _event(data=None, secret=SECRET):
	payload = data or _txn()
	return json.dumps({"status": 200, "data": {"data": payload, "hash": compute_response_hash(payload, secret)}})


def _pr(**overrides):
	doc = {
		"doctype": "Payment Request",
		"name": PR,
		"docstatus": 1,
		"status": "Requested",
		"grand_total": 1.00,
		"currency": "CAD",
		"payment_gateway": "Helcim",
		"reference_name": "SAL-ORD-2026-00001",
		"paid_calls": 0,
	}

	def on_payment_authorized(status=None):
		if status in ("Authorized", "Completed") and doc_ref.status != "Paid":
			doc_ref.status = "Paid"
			doc_ref.paid_calls = int(doc_ref.paid_calls or 0) + 1
			return "/orders"

	doc.update(overrides)
	row = add_doc(doc)
	doc_ref = row
	row.on_payment_authorized = on_payment_authorized
	return row


@pytest.fixture
def site(monkeypatch):
	frappe = install()
	stub = StubClient()
	monkeypatch.setattr("helcim_integration.api.online.get_client", lambda settings=None: stub)
	add_doc(
		{
			"doctype": "Helcim Settings",
			"name": "Helcim Settings",
			"online_enabled": 1,
			"currency": "CAD",
			"api_token": API_TOKEN,
		}
	)
	add_doc({"doctype": "Webshop Settings", "name": "Webshop Settings", "enabled": 1, "payment_success_url": "Orders"})
	_pr()
	return frappe, stub


def test_initialize_posts_exact_amount_and_hides_secrets(site):
	frappe, stub = site
	result = initialize_checkout(PR)
	assert result == {"checkout_token": CHECKOUT}
	assert "secret" not in json.dumps(result).lower()
	assert SECRET not in json.dumps(result)
	assert API_TOKEN not in json.dumps(result)
	assert stub.calls[0]["amount"] == 1.0
	assert stub.calls[0]["currency"] == "CAD"
	checkout = frappe.get_doc("Helcim Online Checkout", "HOC-000001")
	assert checkout.helcim_invoice_number == stub.calls[0]["invoice_number"]
	assert checkout.secret_token == SECRET
	assert checkout.payment_request == PR


def test_initialize_reuses_open_session(site):
	_frappe, stub = site
	first = initialize_checkout(PR)
	second = initialize_checkout(PR)
	assert first == second
	assert len(stub.calls) == 1


def test_valid_hash_marks_paid_once(site):
	frappe, _stub = site
	initialize_checkout(PR)
	result = complete_checkout(PR, CHECKOUT, _event())
	assert result["status"] == "Paid"
	assert result["transaction_id"] == "44158194"
	assert result["redirect_to"] == "/orders"
	assert SECRET not in json.dumps(result)
	assert API_TOKEN not in json.dumps(result)
	pr = frappe.get_doc("Payment Request", PR)
	assert pr.status == "Paid"
	assert pr.paid_calls == 1
	assert pr.helcim_transaction_id == "44158194"


def test_invalid_hash_is_rejected(site):
	frappe, _stub = site
	initialize_checkout(PR)
	bad = json.dumps({"data": {"data": _txn(), "hash": "ab" * 32}})
	with pytest.raises(frappe.ValidationError, match="could not be verified"):
		complete_checkout(PR, CHECKOUT, bad)
	assert frappe.get_doc("Payment Request", PR).status != "Paid"
	assert frappe.get_doc("Payment Request", PR).paid_calls == 0


def test_amount_mismatch_is_rejected(site):
	frappe, _stub = site
	initialize_checkout(PR)
	with pytest.raises(frappe.ValidationError, match="amount"):
		complete_checkout(PR, CHECKOUT, _event(_txn(amount="2.00")))
	assert frappe.get_doc("Payment Request", PR).status != "Paid"


def test_double_submit_does_not_pay_twice(site):
	frappe, _stub = site
	initialize_checkout(PR)
	first = complete_checkout(PR, CHECKOUT, _event())
	second = complete_checkout(PR, CHECKOUT, _event())
	assert first["status"] == "Paid"
	assert second["already_paid"] == 1
	assert frappe.get_doc("Payment Request", PR).paid_calls == 1


def test_disabled_gateway_refuses_initialize(site):
	frappe, stub = site
	frappe.get_single("Helcim Settings").online_enabled = 0
	with pytest.raises(frappe.ValidationError, match="not enabled"):
		initialize_checkout(PR)
	assert stub.calls == []
