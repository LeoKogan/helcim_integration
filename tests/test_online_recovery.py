"""Online payments whose browser never came back, and the single settings page. No network."""

import json

import pytest

from helcim_integration.api import online, webhook
from helcim_integration.api.client import HelcimAPIError, HelcimResponse
from helcim_integration.tasks import reconcile
from tests.fake_frappe import add_doc
from tests.test_webshop_helcim_gateway import PR, TOKEN, _data, _event, _rows, shop  # noqa: F401


class Helcim:
	"""What Helcim knows: approved payments by invoice number."""

	def __init__(self):
		self.payments = []
		self.opened = []
		self.refuse_number = False
		self.lookup_error = None

	def initialize_helcim_pay(self, **kwargs):
		if self.refuse_number and kwargs.get("invoice_number"):
			raise HelcimAPIError("Invalid Invoice Number", status_code=400)
		self.opened.append(kwargs)
		return HelcimResponse(200, {"checkoutToken": TOKEN, "secretToken": "fake-secret-token"}, "", {})

	def get_card_transaction(self, transaction_id):
		self._may_look()
		for row in self.payments:
			if row["transactionId"] == transaction_id:
				return HelcimResponse(200, row, "", {})
		raise HelcimAPIError("not found", status_code=404)

	def list_card_transactions(self, **kwargs):
		self._may_look()
		number = kwargs.get("invoice_number")
		rows = [row for row in self.payments if not number or row.get("invoiceNumber") == number]
		return HelcimResponse(200, rows, "", {})

	def _may_look(self):
		if self.lookup_error:
			raise self.lookup_error


@pytest.fixture
def helcim(shop, monkeypatch):  # noqa: F811
	frappe, pr, _client, _calls = shop
	fake = Helcim()
	monkeypatch.setattr(online, "get_client", lambda settings=None: fake)
	monkeypatch.setattr(online, "HelcimClient", lambda token: fake)
	return frappe, pr, fake


def _pay(frappe, fake, **changes):
	"""The shopper pays in Helcim's window. Nothing comes back from the browser."""
	checkout = _rows(frappe, "Helcim Online Checkout")[-1]
	row = _data(invoiceNumber=checkout.helcim_invoice_number, **changes)
	fake.payments.append(row)
	return row


def _hook(row):
	webhook._process_card_transaction({"id": row["transactionId"]}, "msg_1")


def _age(frappe, minutes):
	checkout = _rows(frappe, "Helcim Online Checkout")[-1]
	created = frappe.utils.add_to_date(frappe.utils.now(), minutes=-minutes)
	checkout.creation = created
	checkout.expires_at = frappe.utils.add_to_date(created, minutes=60)
	return checkout


def test_webhook_books_a_payment_when_the_page_was_closed(helcim):
	frappe, pr, fake = helcim
	online.initialize_checkout(PR)
	row = _pay(frappe, fake)
	_hook(row)
	_hook(row)
	assert pr.status == "Paid"
	assert pr.helcim_transaction_id == "99887766"
	assert len(_rows(frappe, "Payment Entry")) == 1
	assert _rows(frappe, "Helcim Online Checkout")[0].status == "Completed"
	assert not _rows(frappe, "Helcim Transaction")


def test_browser_after_webhook_goes_to_the_thank_you_page(helcim):
	frappe, pr, fake = helcim
	online.initialize_checkout(PR)
	row = _pay(frappe, fake)
	_hook(row)
	result = online.complete_checkout(PR, TOKEN, _event(row))
	assert result["already_paid"] == 1
	assert "/checkout-thanks" in result["redirect_to"]
	assert len(_rows(frappe, "Payment Entry")) == 1


def test_webhook_after_browser_does_not_flag_the_sale(helcim):
	frappe, _pr, fake = helcim
	online.initialize_checkout(PR)
	row = _pay(frappe, fake)
	online.complete_checkout(PR, TOKEN, _event(row))
	_hook(row)
	assert len(_rows(frappe, "Payment Entry")) == 1
	assert not _rows(frappe, "Helcim Transaction")


def test_sweep_books_it_without_webhooks(helcim):
	frappe, pr, fake = helcim
	online.initialize_checkout(PR)
	_pay(frappe, fake)
	online.sweep_checkouts()
	assert pr.status == "Requested"  # the browser gets its chance first
	_age(frappe, 5)
	online.sweep_checkouts()
	assert pr.status == "Paid"
	assert len(_rows(frappe, "Payment Entry")) == 1


def test_sweep_gives_up_on_an_abandoned_window_after_a_day(helcim):
	frappe, _pr, _fake = helcim
	online.initialize_checkout(PR)
	checkout = _age(frappe, 200)
	online.sweep_checkouts()
	assert checkout.status == "Initialized"
	checkout.last_checked_at = None
	_age(frappe, 25 * 60)
	online.sweep_checkouts()
	assert checkout.status == "Expired"


def test_coming_back_an_hour_later_does_not_charge_again(helcim):
	frappe, pr, fake = helcim
	online.initialize_checkout(PR)
	_pay(frappe, fake)
	_age(frappe, 61)
	result = online.initialize_checkout(PR)
	assert result["already_paid"] == 1
	assert pr.status == "Paid"
	assert len(fake.opened) == 1


def test_known_charge_blocks_a_second_one_even_if_helcim_is_down(helcim):
	frappe, pr, fake = helcim
	online.initialize_checkout(PR)
	authorize, pr.on_payment_authorized = pr.on_payment_authorized, lambda status=None: None
	row = _pay(frappe, fake)
	with pytest.raises(frappe.ValidationError, match="not marked paid"):
		online.complete_checkout(PR, TOKEN, _event(row))
	_age(frappe, 61)
	fake.lookup_error = HelcimAPIError("down", status_code=503)
	result = online.initialize_checkout(PR)
	assert result["payment_received"] == 1
	assert "don't pay again" in result["message"]
	assert len(fake.opened) == 1

	pr.on_payment_authorized, fake.lookup_error = authorize, None
	assert online.initialize_checkout(PR)["already_paid"] == 1
	assert len(_rows(frappe, "Payment Entry")) == 1


def test_declined_payment_can_be_tried_again(helcim):
	frappe, pr, fake = helcim
	online.initialize_checkout(PR)
	row = _pay(frappe, fake, status="DECLINED")
	_hook(row)
	_age(frappe, 61)
	assert online.initialize_checkout(PR) == {"checkout_token": TOKEN}
	assert pr.status == "Requested"
	assert len(fake.opened) == 2
	assert not _rows(frappe, "Helcim Transaction")


@pytest.mark.parametrize("changes", [{"amount": "9.99"}, {"currency": "USD"}])
def test_wrong_amount_or_currency_is_kept_for_a_manager(helcim, changes):
	frappe, pr, fake = helcim
	online.initialize_checkout(PR)
	_hook(_pay(frappe, fake, **changes))
	checkout = _rows(frappe, "Helcim Online Checkout")[0]
	assert pr.status == "Requested"
	assert checkout.status == "Failed"
	assert checkout.transaction_id == "99887766"
	assert frappe.errors
	assert not _rows(frappe, "Payment Entry")


def test_second_payment_for_a_paid_order_is_flagged_not_booked(helcim):
	frappe, pr, fake = helcim
	online.initialize_checkout(PR)
	row = _pay(frappe, fake)
	pr.status = "Paid"  # paid another way in the meantime
	_hook(row)
	checkout = _rows(frappe, "Helcim Online Checkout")[0]
	assert checkout.status == "Failed"
	assert "already paid" in checkout.error_message
	assert not _rows(frappe, "Payment Entry")


def test_shopper_can_pay_when_helcim_refuses_our_number(helcim):
	frappe, pr, fake = helcim
	fake.refuse_number = True
	assert online.initialize_checkout(PR) == {"checkout_token": TOKEN}
	assert "invoice_number" not in fake.opened[0]
	assert not _rows(frappe, "Helcim Online Checkout")[0].helcim_invoice_number
	# Without our number the webhook can't tell whose payment it is. The browser clears the flag.
	row = _data(invoiceNumber="INV000123")
	fake.payments.append(row)
	_hook(row)
	orphan = _rows(frappe, "Helcim Transaction")[0]
	assert orphan.orphan_approval == 1
	online.complete_checkout(PR, TOKEN, _event(row))
	assert pr.status == "Paid"
	assert orphan.orphan_approval == 0
	assert orphan.reconciliation_status == "Matched"


def test_daily_check_ignores_booked_online_payments(helcim):
	frappe, _pr, fake = helcim
	online.initialize_checkout(PR)
	row = _pay(frappe, fake)
	online.complete_checkout(PR, TOKEN, _event(row))
	_rows(frappe, "Helcim Online Checkout")[0].modified = frappe.utils.now()
	frappe.errors.clear()
	reconcile.run_daily_reconciliation()
	assert not frappe.errors
	fake.payments.append(_data(transactionId="555"))
	reconcile.run_daily_reconciliation()
	assert "555" in frappe.errors[0]["message"] and "99887766" not in frappe.errors[0]["message"]


@pytest.mark.parametrize(
	"values, expected",
	[
		({"api_token": "live"}, "live"),
		({"api_token": "live", "online_api_token": "own"}, "own"),
		({"api_token": "live", "test_api_token": "test", "test_mode": 1}, "test"),
		({"api_token": "live", "test_mode": 1}, ""),
		({}, ""),
	],
)
def test_which_token_the_shop_uses(shop, values, expected):  # noqa: F811
	frappe = shop[0]
	settings = add_doc({"doctype": "Helcim Settings", "name": "Helcim Settings", "online_enabled": 1, **values})
	assert online._api_token(settings) == expected
	assert online.is_ready() is bool(expected)
	frappe.get_single("Helcim Settings").online_enabled = 0
	assert online.is_ready() is False


def test_messages_never_hold_secrets(helcim):
	frappe, _pr, fake = helcim
	online.initialize_checkout(PR)
	online.complete_checkout(PR, TOKEN, _event(_pay(frappe, fake)))
	assert "fake-secret-token" not in json.dumps(frappe.errors)


def test_browser_waits_its_turn_when_the_webhook_books_first(helcim, monkeypatch):
	frappe, pr, fake = helcim
	online.initialize_checkout(PR)
	row = _pay(frappe, fake)
	book = online.book_payment

	def webhook_was_faster(*args):
		monkeypatch.setattr(online, "book_payment", book)
		_hook(row)
		raise frappe.QueryDeadlockError("Record has changed since last read")

	monkeypatch.setattr(online, "book_payment", webhook_was_faster)
	assert online.complete_checkout(PR, TOKEN, _event(row))["already_paid"] == 1
	assert pr.status == "Paid"
	assert len(_rows(frappe, "Payment Entry")) == 1
