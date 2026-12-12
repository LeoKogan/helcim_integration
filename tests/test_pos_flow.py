"""POS purchase, poll, and submit guard with a fake Frappe site."""

import pytest

from helcim_integration.api.client import HelcimAPIError, HelcimResponse
from helcim_integration.api.pos import get_status, recheck_transaction, start_purchase
from helcim_integration.events import before_cancel, before_submit
from tests.fake_frappe import FakeDoc, add_doc, install


class StubClient:
	def __init__(self):
		self.calls = []
		self.purchase_error = None
		self.listed = []

	def start_purchase(self, device_code, **kwargs):
		self.calls.append((device_code, kwargs))
		if self.purchase_error:
			raise self.purchase_error
		return HelcimResponse(202, None, "", {})

	def list_card_transactions(self, **kwargs):
		self.calls.append(("list", kwargs))
		return HelcimResponse(200, self.listed, "", {})

	def get_card_transaction(self, transaction_id):
		return HelcimResponse(200, {}, "", {})


@pytest.fixture
def site(monkeypatch):
	frappe = install()
	stub = StubClient()
	monkeypatch.setattr("helcim_integration.api.pos.get_client", lambda settings=None: stub)
	add_doc(
		{
			"doctype": "Helcim Settings",
			"name": "Helcim Settings",
			"enabled": 1,
			"test_mode": 1,
			"api_token": "",
			"test_api_token": "test-token-not-real",
			"currency": "CAD",
			"mode_of_payment": "Helcim Card",
			"company": "2624691 ALBERTA LTD",
			"timeout_seconds": 120,
			"http_timeout_seconds": 30,
			"auto_reverse_on_cancel": 0,
		}
	)
	add_doc(
		{
			"doctype": "Helcim Terminal",
			"name": "CFMWEST POS",
			"nickname": "CFMWEST POS",
			"device_code": "433S",
			"pos_profile": "CFM West",
			"is_active": 1,
			"is_default": 1,
			"device_model": "Card Reader GEN3",
		}
	)
	add_doc(
		{
			"doctype": "Mode of Payment Account",
			"name": "Helcim Card-2AL",
			"parent": "Helcim Card",
			"company": "2624691 ALBERTA LTD",
			"default_account": "Helcim Clearing - 2AL",
		}
	)
	invoice = add_doc(
		{
			"doctype": "POS Invoice",
			"name": "ACC-PSINV-2026-00042",
			"docstatus": 0,
			"pos_profile": "CFM West",
			"company": "2624691 ALBERTA LTD",
			"currency": "CAD",
			"customer": "Walk-In",
			"grand_total": 50,
			"is_return": 0,
			"is_consolidated": 0,
			"payments": [],
			"items": [],
		}
	)
	return frappe, stub, invoice


def test_start_purchase_is_pending_and_a_second_charge_is_refused(site):
	_frappe, stub, _invoice = site
	result = start_purchase("ACC-PSINV-2026-00042", 12.5)
	assert result["status"] == "Pending"
	device, body = stub.calls[0]
	assert device == "433S"
	assert body["currency"] == "CAD"
	assert body["transaction_amount"] == 12.5
	assert body["invoice_number"] == result["invoice_number"]
	with pytest.raises(Exception, match="in progress"):
		start_purchase("ACC-PSINV-2026-00042", 12.5)


def test_device_not_listening_cancels_the_attempt(site):
	_frappe, stub, _invoice = site
	stub.purchase_error = HelcimAPIError("The terminal is off, asleep, not logged in, or not in Paired mode.", status_code=409)
	with pytest.raises(Exception, match="Paired mode"):
		start_purchase("ACC-PSINV-2026-00042", 12.5)
	rows = _frappe.get_all("Helcim Transaction", fields=["status", "error_message"])
	assert rows[0]["status"] == "Cancelled"


def test_uncertain_http_failure_stays_pending(site):
	_frappe, stub, _invoice = site
	stub.purchase_error = HelcimAPIError("Could not reach Helcim.", status_code=None)
	result = start_purchase("ACC-PSINV-2026-00042", 12.5)
	assert result["uncertain"] is True
	assert result["status"] == "Pending"


def test_poll_applies_an_approval_and_masks_the_card(site):
	frappe, stub, invoice = site
	started = start_purchase("ACC-PSINV-2026-00042", 12.5)
	stub.listed = [
		{
			"transactionId": 25764674,
			"status": "APPROVED",
			"amount": 12.5,
			"currency": "CAD",
			"invoiceNumber": started["invoice_number"],
			"cardType": "MC",
			"cardNumber": "5454545454",
			"cardToken": "do-not-store",
			"approvalCode": "T7E8ST",
			"cardBatchId": 355,
		}
	]
	status = get_status(started["transaction"])
	assert status["status"] == "Approved"
	assert status["transaction_id"] == "25764674"
	assert invoice.payments[0].get("amount") == 12.5
	assert invoice.payments[0].get("reference_no") == "25764674"
	assert invoice.payments[0].get("mode_of_payment") == "Helcim Card"
	stored = frappe.get_doc("Helcim Transaction", started["transaction"])
	assert "do-not-store" not in (stored.raw_response or "")
	assert stored.card_number_masked == "545454******5454"
	assert frappe.realtime


def test_late_approval_after_timeout_is_applied_once(site):
	frappe, stub, invoice = site
	started = start_purchase("ACC-PSINV-2026-00042", 12.5)
	doc = frappe.get_doc("Helcim Transaction", started["transaction"])
	doc.status = "Timed Out"
	doc.creation = "2026-12-12 17:00:00"
	stub.listed = [
		{
			"transactionId": 99,
			"status": "APPROVED",
			"amount": 12.5,
			"currency": "CAD",
			"invoiceNumber": started["invoice_number"],
			"cardType": "VI",
			"cardNumber": "4124939999999990",
		}
	]
	status = recheck_transaction(doc.name)
	assert status["status"] == "Approved"
	assert status["late_approval"] is True
	assert len(invoice.payments) == 1
	# A second poll must not add another payment row.
	get_status(doc.name)
	assert len(invoice.payments) == 1


def test_late_approval_on_a_submitted_invoice_is_an_orphan(site):
	frappe, stub, invoice = site
	started = start_purchase("ACC-PSINV-2026-00042", 12.5)
	invoice.docstatus = 1
	doc = frappe.get_doc("Helcim Transaction", started["transaction"])
	doc.status = "Timed Out"
	stub.listed = [
		{
			"transactionId": 100,
			"status": "APPROVED",
			"amount": 12.5,
			"invoiceNumber": started["invoice_number"],
			"cardType": "MC",
		}
	]
	status = recheck_transaction(doc.name)
	assert status["orphan_approval"] is True
	assert invoice.payments == []


def test_recheck_allows_a_new_attempt_only_after_timeout_was_confirmed_empty(site):
	frappe, stub, _invoice = site
	started = start_purchase("ACC-PSINV-2026-00042", 12.5)
	doc = frappe.get_doc("Helcim Transaction", started["transaction"])
	doc.status = "Timed Out"
	doc.rechecked = 0
	with pytest.raises(Exception, match="Recheck"):
		start_purchase("ACC-PSINV-2026-00042", 5)
	stub.listed = []
	doc.creation = "2026-12-12 17:00:00"
	recheck_transaction(doc.name)
	# The timed-out row is no longer Pending, and it has been rechecked.
	follow = start_purchase("ACC-PSINV-2026-00042", 5)
	assert follow["invoice_number"] != started["invoice_number"]
	assert follow["status"] == "Pending"


def _payment(mode, amount):
	return FakeDoc({"mode_of_payment": mode, "amount": amount, "reference_no": ""})


def test_before_submit_accepts_split_tender_and_blocks_a_bare_helcim_amount(site):
	_frappe, _stub, invoice = site
	invoice.payments = [_payment("Cash", 20), _payment("Helcim Card", 30)]
	with pytest.raises(Exception, match="does not match"):
		before_submit(invoice)
	add_doc(
		{
			"doctype": "Helcim Transaction",
			"name": "HCT-OK",
			"status": "Approved",
			"transaction_type": "Purchase",
			"amount": 30,
			"invoice_doctype": "POS Invoice",
			"invoice": invoice.name,
			"transaction_id": "55",
			"card_type": "MC",
		}
	)
	before_submit(invoice)


def test_before_submit_return_and_cancel(site):
	_frappe, _stub, invoice = site
	invoice.payments = [_payment("Helcim Card", 0)]
	before_submit(invoice)
	before_cancel(invoice)

	invoice.payments = [_payment("Helcim Card", 18)]
	add_doc(
		{
			"doctype": "Helcim Transaction",
			"name": "HCT-SALE",
			"status": "Approved",
			"transaction_type": "Purchase",
			"amount": 18,
			"invoice_doctype": "POS Invoice",
			"invoice": invoice.name,
			"card_type": "MC",
			"card_batch_id": "",
		}
	)
	before_submit(invoice)
	with pytest.raises(Exception, match="Reverse|refund|batch"):
		before_cancel(invoice)

	add_doc(
		{
			"doctype": "Helcim Transaction",
			"name": "HCT-REV",
			"status": "Reversed",
			"transaction_type": "Reverse",
			"amount": 18,
			"invoice_doctype": "POS Invoice",
			"invoice": invoice.name,
		}
	)
	before_cancel(invoice)

	return_invoice = add_doc(
		{
			"doctype": "POS Invoice",
			"name": "ACC-PSINV-RET-1",
			"docstatus": 0,
			"company": "2624691 ALBERTA LTD",
			"is_return": 1,
			"is_consolidated": 0,
			"payments": [_payment("Helcim Card", -18)],
			"items": [],
		}
	)
	with pytest.raises(Exception, match="refund"):
		before_submit(return_invoice)
	add_doc(
		{
			"doctype": "Helcim Transaction",
			"name": "HCT-REF",
			"status": "Refunded",
			"transaction_type": "Refund",
			"amount": 18,
			"invoice_doctype": "POS Invoice",
			"invoice": return_invoice.name,
		}
	)
	before_submit(return_invoice)
