"""Mocked tests for the online shop Helcim gateway. No network and no live charge."""

import hashlib
import json

import pytest

from helcim_integration.api import online
from helcim_integration.api.client import HelcimAPIError, HelcimClient, HelcimResponse
from tests.fake_frappe import add_doc, install

PR = "ACC-PRQ-2026-00042"
TOKEN = "checkouttoken123456789"
SECRET = "fake-secret-token"


def _rows(frappe, doctype):
	return [doc for (kind, _name), doc in frappe.docs.items() if kind == doctype]


def _data(**changes):
	data = {
		"amount": "1.05",
		"currency": "CAD",
		"status": "APPROVED",
		"transactionId": "99887766",
		"type": "purchase",
	}
	data.update(changes)
	return data


def _event(data=None, secret=SECRET):
	data = data or _data()
	raw = json.dumps(data, separators=(",", ":"), ensure_ascii=True)
	digest = hashlib.sha256((raw + secret).encode()).hexdigest()
	return json.dumps({"status": "SUCCESS", "data": data, "hash": digest})


@pytest.fixture
def shop(monkeypatch):
	frappe = install()
	add_doc(
		{
			"doctype": "Helcim Settings",
			"name": "Helcim Settings",
			"online_enabled": 1,
			"currency": "CAD",
			"api_token": "fake-api-token",
		}
	)
	add_doc({"doctype": "Webshop Settings", "name": "Webshop Settings", "enabled": 1, "payment_success_url": "Orders"})
	pr = add_doc(
		{
			"doctype": "Payment Request",
			"name": PR,
			"docstatus": 1,
			"status": "Requested",
			"grand_total": 1.05,
			"currency": "CAD",
			"payment_gateway": "Helcim",
			"reference_doctype": "Sales Order",
			"reference_name": "SAL-ORD-2026-00042",
			"webshop_return_url": "/checkout-thanks?order=SAL-ORD-2026-00042&key=fake",
		}
	)

	def authorize(status=None):
		# ERPNext Payment Request: create a Payment Entry and, for the shop, a Sales Invoice.
		if status == "Completed" and pr.status != "Paid":
			add_doc(
				{
					"doctype": "Payment Entry",
					"name": f"ACC-PAY-{len(_rows(frappe, 'Payment Entry')) + 1}",
					"paid_amount": 1.05,
					"paid_to": "Helcim Clearing - CG",
					"reference_no": PR,
				}
			)
			add_doc(
				{
					"doctype": "Sales Invoice",
					"name": f"ACC-SINV-{len(_rows(frappe, 'Sales Invoice')) + 1}",
					"sales_order": pr.reference_name,
					"grand_total": 1.05,
				}
			)
			pr.status = "Paid"

	pr.on_payment_authorized = authorize

	calls = []
	client = HelcimClient("fake-api-token")

	def request(method, path, **kwargs):
		calls.append({"method": method, "path": path, **kwargs})
		return HelcimResponse(200, {"checkoutToken": TOKEN, "secretToken": SECRET}, "", {})

	monkeypatch.setattr(client, "request", request)
	monkeypatch.setattr(online, "get_client", lambda settings=None: client)
	return frappe, pr, client, calls


def test_payment_window_asks_helcim_to_create_our_invoice(shop):
	frappe, _pr, _client, calls = shop
	result = online.initialize_checkout(PR)
	assert result == {"checkout_token": TOKEN}
	number = _rows(frappe, "Helcim Online Checkout")[0].helcim_invoice_number
	assert number.isalnum() and len(number) == 20
	assert [(call["method"], call["path"]) for call in calls] == [("POST", "/helcim-pay/initialize")]
	body = calls[0]["json_body"]
	# The plain invoiceNumber field only takes invoices Helcim already has.
	assert "invoiceNumber" not in body
	assert body["invoiceRequest"]["invoiceNumber"] == number
	assert sum(row["quantity"] * row["price"] for row in body["invoiceRequest"]["lineItems"]) == body["amount"]
	assert not _rows(frappe, "Payment Entry")
	assert not _rows(frappe, "Sales Invoice")


def test_failed_token_request_creates_no_session(shop, monkeypatch):
	frappe, _pr, client, _calls = shop

	def fail(*args, **kwargs):
		raise HelcimAPIError("Helcim returned HTTP 400.")

	monkeypatch.setattr(client, "request", fail)
	with pytest.raises(frappe.ValidationError, match="Could not start"):
		online.initialize_checkout(PR)
	assert not _rows(frappe, "Helcim Online Checkout")


def test_valid_hash_creates_payment_entry_and_invoice_once(shop):
	frappe, pr, _client, calls = shop
	online.initialize_checkout(PR)
	event = _event()

	first = online.complete_checkout(PR, TOKEN, event)
	second = online.complete_checkout(PR, TOKEN, event)
	third = online.complete_checkout(PR, TOKEN, event)

	assert first["status"] == "Paid"
	assert first["redirect_to"].endswith("/checkout-thanks?order=SAL-ORD-2026-00042&key=fake")
	assert second["already_paid"] == 1
	assert third["already_paid"] == 1
	assert pr.status == "Paid"

	payments = _rows(frappe, "Payment Entry")
	invoices = _rows(frappe, "Sales Invoice")
	assert len(payments) == 1
	assert len(invoices) == 1
	assert payments[0].paid_to == "Helcim Clearing - CG"
	assert payments[0].reference_no == "99887766"
	assert invoices[0].sales_order == "SAL-ORD-2026-00042"

	again = online.initialize_checkout(PR)
	assert again["already_paid"] == 1
	assert len(calls) == 1


@pytest.mark.parametrize(
	"event",
	[
		_event(secret="wrong-secret"),
		json.dumps({"data": _data(amount="0.01"), "hash": json.loads(_event())["hash"]}),
		json.dumps({"data": _data()}),
	],
	ids=["wrong-secret", "tampered-data", "missing-hash"],
)
def test_bad_hash_creates_nothing(shop, event):
	frappe, pr, _client, _calls = shop
	online.initialize_checkout(PR)
	with pytest.raises(frappe.ValidationError, match="could not be verified"):
		online.complete_checkout(PR, TOKEN, event)
	assert pr.status == "Requested"
	assert not _rows(frappe, "Payment Entry")
	assert not _rows(frappe, "Sales Invoice")


@pytest.mark.parametrize(
	"changes, message",
	[
		({"amount": "9.99"}, "amount"),
		({"currency": "USD"}, "currency"),
		({"status": "DECLINED"}, "did not approve"),
	],
)
def test_signed_but_invalid_payment_creates_nothing(shop, changes, message):
	frappe, pr, _client, _calls = shop
	online.initialize_checkout(PR)
	with pytest.raises(frappe.ValidationError, match=message):
		online.complete_checkout(PR, TOKEN, _event(_data(**changes)))
	assert pr.status == "Requested"
	assert not _rows(frappe, "Payment Entry")
	assert not _rows(frappe, "Sales Invoice")


def test_confirmation_fails_if_erpnext_does_not_record_payment(shop):
	frappe, pr, _client, _calls = shop
	online.initialize_checkout(PR)
	pr.on_payment_authorized = lambda status=None: None
	with pytest.raises(frappe.ValidationError, match="not marked paid"):
		online.complete_checkout(PR, TOKEN, _event())
	assert pr.status == "Requested"
	assert _rows(frappe, "Helcim Online Checkout")[0].status == "Initialized"
