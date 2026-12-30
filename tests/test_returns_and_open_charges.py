"""Refunding a return from the till, and sales paid another way while the card is open."""

import pytest

from helcim_integration.events import before_submit
from tests.fake_frappe import FakeDoc, add_doc
from tests.test_pos_flow import site  # noqa: F401 - pytest fixture
from tests.test_review_fixes import INVOICE, _sale, shop  # noqa: F401 - pytest fixture

RETURN = "ACC-PSINV-2026-00043"


def _return(total=-18, **extra):
	return add_doc(
		{
			"doctype": "POS Invoice",
			"name": RETURN,
			"docstatus": 0,
			"is_return": 1,
			"return_against": INVOICE,
			"pos_profile": "Main Store",
			"grand_total": total,
			"currency": "CAD",
			"payments": [FakeDoc({"mode_of_payment": "Helcim Card", "amount": total})],
			**extra,
		}
	)


def _kinds(stub):
	return [call[0] for call in stub.calls if call[0] in {"refund", "reverse"}]


def test_full_return_in_an_open_batch_is_a_void(shop):  # noqa: F811
	from helcim_integration.api.pos import refund_return

	frappe, stub, _invoice = shop
	_sale()
	ret = _return()
	stub.reverse_response = {"transactionId": 7002, "status": "APPROVED", "amount": 18}
	assert refund_return(RETURN, 18)["status"] == "Reversed"
	assert _kinds(stub) == ["reverse"]
	assert ret.payments[0].reference_no == "7002"
	assert frappe.docs[("Helcim Transaction", "HCT-SALE")].reconciliation_status != "Needs Review"
	with pytest.raises(frappe.ValidationError, match="already has a card refund"):
		refund_return(RETURN, 18)


def test_partial_return_is_a_refund_and_stays_within_the_return(shop):  # noqa: F811
	from helcim_integration.api.pos import refund_return

	frappe, stub, _invoice = shop
	_sale()
	_return(total=-5)
	with pytest.raises(frappe.ValidationError, match="more than this return"):
		refund_return(RETURN, 18)
	assert refund_return(RETURN, 5)["status"] == "Refunded"
	assert _kinds(stub) == ["refund"]


def test_only_chosen_roles_can_refund(shop):  # noqa: F811
	from helcim_integration.api.pos import refund_return

	frappe, stub, _invoice = shop
	_sale()
	_return(total=-5)
	frappe.session.user = "manager@example.com"
	frappe.roles = ["Store Manager"]
	with pytest.raises(frappe.PermissionError):
		refund_return(RETURN, 5)
	assert not _kinds(stub)
	frappe.get_single("Helcim Settings").refund_roles = [FakeDoc({"role": "Store Manager"})]
	assert refund_return(RETURN, 5)["status"] == "Refunded"


def test_a_return_or_more_than_the_sale_cannot_be_charged(shop):  # noqa: F811
	from helcim_integration.api.pos import start_purchase

	frappe, _stub, invoice = shop
	_return()
	with pytest.raises(frappe.ValidationError, match="This is a return"):
		start_purchase(RETURN, 18)
	invoice.grand_total = 18
	with pytest.raises(frappe.ValidationError, match="more than the sale"):
		start_purchase(INVOICE, 180)


@pytest.mark.parametrize(
	("status", "rechecked", "blocked"),
	[
		("Pending", 0, True),
		("Timed Out", 0, True),
		("Timed Out", 1, False),
		("Approved", 0, True),
		("Declined", 0, False),
		("Cancelled", 0, False),
	],
)
def test_cash_is_refused_while_the_card_may_be_charged(shop, status, rechecked, blocked):  # noqa: F811
	frappe, _stub, invoice = shop
	_sale(status=status, rechecked=rechecked)
	invoice.payments = [FakeDoc({"mode_of_payment": "Cash", "amount": 18})]
	if blocked:
		with pytest.raises(frappe.ValidationError):
			before_submit(invoice)
	else:
		before_submit(invoice)


def test_test_mode_never_uses_the_live_token(shop):  # noqa: F811
	from helcim_integration.api.pos import _token

	frappe, _stub, _invoice = shop
	settings = frappe.get_single("Helcim Settings")
	settings.api_token = "live"
	assert _token(settings) == "test-token-not-real"
	settings.test_api_token = ""
	with pytest.raises(frappe.ValidationError, match="Test Mode"):
		_token(settings)
	settings.test_mode = 0
	assert _token(settings) == "live"
