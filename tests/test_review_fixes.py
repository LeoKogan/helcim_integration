"""Regression tests for the issues found in the code review."""

import json

import pytest

from helcim_integration.api.client import HelcimAPIError, HelcimError, HelcimResponse
from helcim_integration.api.state import (
	REVERSED,
	decide_poll_update,
	make_invoice_number,
)
from tests.fake_frappe import FakeDoc, add_doc
from tests.test_pos_flow import StubClient, site  # noqa: F401 - pytest fixture

INVOICE = "ACC-PSINV-2026-00042"


class Stub(StubClient):
	def __init__(self):
		super().__init__()
		self.detail = {}
		self.refund_error = None
		self.reverse_response = None
		self.batch_closed = False

	def get_card_transaction(self, transaction_id):
		self.calls.append(("get", transaction_id))
		row = self.detail.get(str(transaction_id))
		if row is None:
			raise HelcimAPIError("not found", status_code=404)
		return HelcimResponse(200, row, "", {})

	def get_card_batch(self, batch_id):
		return HelcimResponse(200, {"id": batch_id, "closed": self.batch_closed}, "", {})

	def refund(self, **kwargs):
		self.calls.append(("refund", kwargs))
		if self.refund_error:
			raise self.refund_error
		return HelcimResponse(200, {"transactionId": 7001, "status": "APPROVED", "amount": kwargs["amount"]}, "", {})

	def reverse(self, **kwargs):
		self.calls.append(("reverse", kwargs))
		return HelcimResponse(200, self.reverse_response, "", {})


@pytest.fixture
def shop(site, monkeypatch):  # noqa: F811
	frappe, _old, invoice = site
	stub = Stub()
	monkeypatch.setattr("helcim_integration.api.pos.get_client", lambda settings=None: stub)
	return frappe, stub, invoice


def _sale(name="HCT-SALE", **extra):
	data = {
		"doctype": "Helcim Transaction",
		"name": name,
		"status": "Approved",
		"transaction_type": "Purchase",
		"amount": 18,
		"currency": "CAD",
		"invoice_number": f"{name}-A1",
		"transaction_id": "5001",
		"card_type": "MC",
		"card_batch_id": "355",
		"device_code": "AB12",
		"invoice_doctype": "POS Invoice",
		"invoice": INVOICE,
		"ip_address": "203.0.113.10",
	}
	data.update(extra)
	return add_doc(data)


# 1. invoice numbers ---------------------------------------------------------


def test_invoice_numbers_do_not_collide_across_similar_invoice_names():
	names = [
		"ACC-PSINV-2026-00001",
		"ACC-PSINV-2026-00001-1",
		"ACC-SINV-RET-2026-00012",
		"ACC-SINV-RET-2026-00013",
	]
	numbers = [make_invoice_number(name, 1, []) for name in names]
	assert len(set(numbers)) == len(numbers)
	assert all(len(number) <= 20 for number in numbers)
	tenth = {make_invoice_number(f"ACC-PSINV-2026-0000{i}", 10, []) for i in range(1, 10)}
	assert len(tenth) == 9


def test_invoice_number_skips_numbers_used_by_other_invoices():
	taken = {"ACCPSINV202600042-A1"}
	assert make_invoice_number(INVOICE, 1, [], is_taken=taken.__contains__) == "ACCPSINV202600042-A2"


def test_start_purchase_avoids_a_number_another_invoice_already_holds(shop):
	_frappe, _stub, _invoice = shop
	_sale("HCT-OTHER", invoice_number="ACCPSINV202600042-A1", invoice="ACC-PSINV-2026-00099", status="Cancelled")
	result = frappe_start(INVOICE, 5)
	assert result["invoice_number"] != "ACCPSINV202600042-A1"


def frappe_start(name, amount):
	from helcim_integration.api.pos import start_purchase

	return start_purchase(name, amount)


# 2. auto reverse on cancel ---------------------------------------------------


def test_cancel_is_blocked_when_helcim_declines_the_auto_reverse(shop):
	frappe, stub, invoice = shop
	from helcim_integration.events import before_cancel

	frappe.get_doc("Helcim Settings", "Helcim Settings").auto_reverse_on_cancel = 1
	invoice.docstatus = 1
	invoice.payments = [FakeDoc({"mode_of_payment": "Helcim Card", "amount": 18})]
	_sale()
	stub.reverse_response = {"transactionId": 6001, "status": "DECLINED", "amount": 18}
	with pytest.raises(Exception, match="did not confirm the void"):
		before_cancel(invoice)

	stub.reverse_response = {"transactionId": 6002, "status": "APPROVED", "amount": 18}
	frappe.get_doc("Helcim Transaction", "HCT-SALE").status = "Approved"
	before_cancel(invoice)
	assert frappe.get_doc("Helcim Transaction", "HCT-SALE").status == "Reversed"


# 3. webhook delivery ----------------------------------------------------------


def _settings_with_token(frappe):
	frappe.get_doc("Helcim Settings", "Helcim Settings").webhook_verifier_token = "dGVzdC12ZXJpZmllci1rZXk="


def _deliver(frappe, body, webhook_id):
	from tests.test_webhook_flow import _deliver as deliver

	_settings_with_token(frappe)
	return deliver(frappe, body, webhook_id=webhook_id)


def test_queue_failure_processes_inline_and_keeps_the_receipt(shop):
	frappe, stub, _invoice = shop
	_sale(transaction_id="5001")
	stub.detail["5001"] = {"transactionId": 5001, "status": "APPROVED", "amount": 18, "type": "purchase"}
	frappe.enqueue_error = RuntimeError("redis down")
	status, _ = _deliver(frappe, {"id": "5001", "type": "cardTransaction"}, "msg_inline")
	assert status == 200
	receipt = frappe.get_doc("Helcim Webhook Receipt", "msg_inline")
	assert receipt.outcome == "processed"
	assert json.loads(receipt.payload)["id"] == "5001"


def test_failed_job_is_recorded_and_retried_by_the_sweep(shop):
	frappe, stub, _invoice = shop
	from helcim_integration.api.webhook import process_event, retry_receipts

	_sale(transaction_id="5001")
	status, _ = _deliver(frappe, {"id": "5001", "type": "cardTransaction"}, "msg_retry")
	assert status == 200
	job = frappe.jobs[-1]
	# Helcim lookup fails the first time.
	with pytest.raises(HelcimAPIError):
		process_event(payload=job["payload"], webhook_id=job["webhook_id"])
	receipt = frappe.get_doc("Helcim Webhook Receipt", "msg_retry")
	assert receipt.outcome == "failed"
	assert receipt.attempts == 1
	assert frappe.rollbacks >= 1

	stub.detail["5001"] = {"transactionId": 5001, "status": "APPROVED", "amount": 18, "type": "purchase"}
	retry_receipts()
	assert receipt.outcome == "processed"
	assert receipt.attempts == 2


# 4. sweep starvation -----------------------------------------------------------


def test_sweep_still_reaches_new_rows_behind_old_timed_out_rows(shop, monkeypatch):
	_frappe, _stub, _invoice = shop
	from helcim_integration.tasks import poll_pending

	for i in range(60):
		_sale(f"HCT-OLD{i}", status="Timed Out", creation="2026-12-01 10:00:00", transaction_id=None)
	_sale("HCT-NEW", status="Pending", creation="2026-12-12 17:59:00", transaction_id=None)
	seen = []
	monkeypatch.setattr("helcim_integration.api.pos.sync_transaction", lambda name, **kw: seen.append(name))
	monkeypatch.setattr("helcim_integration.api.webhook.retry_receipts", lambda: None)
	poll_pending.sweep_pending()
	assert seen == ["HCT-NEW"]


# 5. amount mismatch -------------------------------------------------------------


def test_amount_mismatch_leaves_the_reader_free_and_applies_nothing(shop):
	frappe, stub, invoice = shop
	from helcim_integration.api.pos import _device_has_pending, get_status

	started = frappe_start(INVOICE, 12.5)
	stub.listed = [
		{"transactionId": 42, "status": "APPROVED", "amount": 125.0, "invoiceNumber": started["invoice_number"]}
	]
	result = get_status(started["transaction"])
	assert result["status"] == "Approved"
	assert result["orphan_approval"] is True
	assert invoice.payments == []
	doc = frappe.get_doc("Helcim Transaction", started["transaction"])
	assert doc.reconciliation_status == "Amount Mismatch"
	assert doc.amount == 125.0
	assert not _device_has_pending("AB12")


# 6. refund webhook matched by the sale's invoice number ---------------------------


def test_refund_webhook_never_overwrites_the_original_sale(shop):
	_frappe, stub, _invoice = shop
	from helcim_integration.api.webhook import process_event

	sale = _sale(status="Refunded")
	stub.detail["7001"] = {
		"transactionId": 7001,
		"status": "APPROVED",
		"amount": 18,
		"type": "refund",
		"invoiceNumber": sale.invoice_number,
	}
	add_doc({"doctype": "Helcim Webhook Receipt", "name": "msg_ref", "webhook_id": "msg_ref", "outcome": "received"})
	with pytest.raises(Exception, match="does not match"):
		process_event(payload={"id": "7001", "type": "cardTransaction"}, webhook_id="msg_ref")
	assert sale.transaction_id == "5001"
	assert sale.status == "Refunded"


# 7. recheck of a refunded or reversed sale -------------------------------------------


def test_recheck_does_not_undo_a_reversal():
	decision = decide_poll_update(current_status=REVERSED, helcim_status="APPROVED", invoice_docstatus=2)
	assert decision.new_status == REVERSED
	assert not decision.apply_payment and not decision.orphan


# 8. permissions ------------------------------------------------------------------------


def test_users_without_access_cannot_read_or_recheck_attempts(shop, monkeypatch):
	frappe, _stub, _invoice = shop
	from helcim_integration.api.pos import (
		get_status,
		ping_terminal,
		recheck_transaction,
	)

	_sale()
	frappe.roles = ["Customer"]
	frappe.session.user = "someone@example.com"
	monkeypatch.setattr(frappe, "has_permission", lambda *a, **k: False)
	for call in (lambda: get_status("HCT-SALE"), lambda: recheck_transaction("HCT-SALE")):
		with pytest.raises(frappe.PermissionError):
			call()
	with pytest.raises(frappe.PermissionError):
		ping_terminal("MAIN COUNTER POS")


# 9. credit refunds -------------------------------------------------------------------------


def test_uncertain_credit_refund_blocks_a_second_refund_but_not_the_reader(shop):
	frappe, stub, _invoice = shop
	from helcim_integration.api.pos import _device_has_pending, refund_transaction

	frappe.roles = ["Accounts Manager"]
	_sale(card_type="VI")
	stub.batch_closed = True
	stub.refund_error = HelcimAPIError("Could not reach Helcim.", status_code=None)
	with pytest.raises(Exception, match="Could not reach"):
		refund_transaction("HCT-SALE", amount=5)
	pending = [d for (t, _), d in frappe.docs.items() if t == "Helcim Transaction" and d.transaction_type == "Refund"]
	assert pending[0].status == "Pending"
	assert not pending[0].device_code
	assert not _device_has_pending("AB12")

	# Outside the idempotency window, a new refund would use a new key: refuse it.
	pending[0].creation = "2026-12-12 17:00:00"
	stub.refund_error = None
	with pytest.raises(Exception, match="not known"):
		refund_transaction("HCT-SALE", amount=5)


def test_refused_credit_refund_is_closed(shop):
	frappe, stub, _invoice = shop
	from helcim_integration.api.pos import refund_transaction

	frappe.roles = ["Accounts Manager"]
	_sale(card_type="VI")
	stub.batch_closed = True
	stub.refund_error = HelcimAPIError("Bad request", status_code=400)
	with pytest.raises(Exception, match="Bad request"):
		refund_transaction("HCT-SALE", amount=5)
	refunds = [d for (t, _), d in frappe.docs.items() if t == "Helcim Transaction" and d.transaction_type == "Refund"]
	assert refunds[0].status == "Cancelled"


# 10. start errors that certainly did not reach the reader --------------------------------


@pytest.mark.parametrize("error", [HelcimAPIError("Bad amount", status_code=422), HelcimError("Bad device code")])
def test_refused_start_does_not_leave_the_reader_blocked(shop, error):
	_frappe, stub, _invoice = shop
	from helcim_integration.api.pos import _device_has_pending

	stub.purchase_error = error
	with pytest.raises(Exception, match="Bad"):
		frappe_start(INVOICE, 5)
	assert not _device_has_pending("AB12")


# 11. latest attempt --------------------------------------------------------------------------


def test_pos_context_latest_is_the_newest_attempt(shop):
	_frappe, _stub, _invoice = shop
	from helcim_integration.api.pos import get_pos_context

	_sale("HCT-A", status="Declined", creation="2026-12-12 17:00:00", transaction_id=None)
	_sale("HCT-B", status="Pending", creation="2026-12-12 17:59:00", transaction_id=None)
	assert get_pos_context(INVOICE)["latest"]["name"] == "HCT-B"


# 12. realtime payload --------------------------------------------------------------------------


def test_realtime_payload_names_the_invoice(shop):
	frappe, stub, _invoice = shop
	from helcim_integration.api.pos import get_status

	started = frappe_start(INVOICE, 12.5)
	stub.listed = [{"transactionId": 43, "status": "APPROVED", "amount": 12.5, "invoiceNumber": started["invoice_number"]}]
	get_status(started["transaction"])
	assert frappe.realtime[-1]["message"]["invoice"] == INVOICE


# 13. reconciliation ------------------------------------------------------------------------------


def test_reconciliation_keeps_manager_flags_and_confirms_missing_rows(shop):
	frappe, stub, _invoice = shop
	from helcim_integration.tasks import reconcile

	_sale("HCT-REVIEW", transaction_id="5001", reconciliation_status="Needs Review", creation="2026-12-12 10:00:00")
	_sale("HCT-PAGE2", transaction_id="5002", creation="2026-12-12 10:00:00")
	stub.listed = [{"transactionId": 5001, "status": "APPROVED", "amount": 18}]
	stub.detail["5002"] = {"transactionId": 5002, "status": "APPROVED", "amount": 18}
	reconcile.run_daily_reconciliation()
	assert frappe.get_doc("Helcim Transaction", "HCT-REVIEW").reconciliation_status == "Needs Review"
	assert frappe.get_doc("Helcim Transaction", "HCT-PAGE2").reconciliation_status == "Matched"
