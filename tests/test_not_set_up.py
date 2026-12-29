"""The Helcim method is on every register, so it must take no payment before Helcim is set up."""

import pytest

from helcim_integration import events
from helcim_integration.api.pos import get_pos_context
from tests.fake_frappe import FakeDoc
from tests.test_pos_flow import site  # noqa: F401 - pytest fixture

INVOICE = "ACC-PSINV-2026-00042"


def _off(frappe, **values):
	settings = frappe.get_single("Helcim Settings")
	for field, value in (values or {"enabled": 0}).items():
		setattr(settings, field, value)
	return settings


def _invoice(**payments):
	rows = [FakeDoc({"mode_of_payment": mode.replace("_", " "), "amount": amount}) for mode, amount in payments.items()]
	return FakeDoc(
		{
			"doctype": "POS Invoice",
			"name": INVOICE,
			"company": "Example Company",
			"payments": rows,
			"items": [],
			"is_return": 0,
			"is_consolidated": 0,
		}
	)


@pytest.mark.parametrize("values", [{"enabled": 0}, {"test_api_token": ""}])
def test_sale_on_helcim_is_refused_until_it_is_set_up(site, values):  # noqa: F811
	frappe = site[0]
	_off(frappe, **values)
	with pytest.raises(frappe.ValidationError, match="isn't set up yet"):
		events.before_submit(_invoice(Helcim_Card=18))


def test_other_payments_are_not_affected(site):  # noqa: F811
	_off(site[0])
	events.before_submit(_invoice(Cash=18, Helcim_Card=0))


def test_till_is_told_why(site):  # noqa: F811
	_off(site[0])
	context = get_pos_context(INVOICE)
	assert context["enabled"] is False
	assert context["mode_of_payment"] == "Helcim Card"
	assert "isn't set up yet" in context["message"]


def test_other_message_once_it_is_set_up(site):  # noqa: F811
	frappe = site[0]
	with pytest.raises(frappe.ValidationError, match="does not match an approved card payment"):
		events.before_submit(_invoice(Helcim_Card=18))
