"""Checkout page availability. No network and no live charge."""

import importlib.util
import types
from pathlib import Path

import pytest

from helcim_integration.api.online import (
	SHOPPER_MESSAGES,
	checkout_availability,
	initialize_checkout,
	note_checkout_unavailable,
	request_allows_helcim_pay,
)
from tests.fake_frappe import add_doc, install

API_TOKEN = "online-api-token-not-real"
PR = "ACC-PRQ-2026-00001"
ORDER = "SAL-ORD-2026-00001"
PAGE = Path(__file__).resolve().parents[1] / "helcim_integration" / "www" / "helcim_checkout.py"


class Context(dict):
	def __getattr__(self, name):
		try:
			return self[name]
		except KeyError as exc:
			raise AttributeError(name) from exc

	def __setattr__(self, name, value):
		self[name] = value


def _load_page():
	spec = importlib.util.spec_from_file_location("helcim_checkout_page", PAGE)
	module = importlib.util.module_from_spec(spec)
	spec.loader.exec_module(module)
	return module


def _request(*, scheme="https", host="shop.example.com", headers=None, is_secure=None):
	return types.SimpleNamespace(
		scheme=scheme,
		host=host,
		headers=headers or {},
		is_secure=scheme == "https" if is_secure is None else is_secure,
	)


def _set_request(frappe, request):
	frappe.request = request
	frappe.local.request = request


@pytest.fixture
def site():
	frappe = install()
	add_doc(
		{
			"doctype": "Helcim Online Settings",
			"name": "Helcim Online Settings",
			"enabled": 1,
			"currency": "CAD",
			"api_token": API_TOKEN,
		}
	)
	add_doc(
		{
			"doctype": "Payment Request",
			"name": PR,
			"docstatus": 1,
			"status": "Requested",
			"grand_total": 1.00,
			"currency": "CAD",
			"payment_gateway": "Helcim",
			"reference_doctype": "Sales Order",
			"reference_name": ORDER,
		}
	)
	_set_request(frappe, _request())
	frappe.form_dict = {"payment_request": PR}
	return frappe


def test_https_with_settings_can_pay(site):
	result = checkout_availability(PR)
	assert result["can_pay"] is True
	assert result["reason"] == ""
	assert result["message"] == ""
	assert result["return_url"] == f"/orders/{ORDER}"
	assert result["return_label"] == "Back to your order"
	assert API_TOKEN not in str(result)


def test_plain_http_lan_cannot_pay(site):
	_set_request(site, _request(scheme="http", host="192.168.1.40:8000"))
	result = checkout_availability(PR)
	assert result["can_pay"] is False
	assert result["reason"] == "insecure"
	assert result["message"] == SHOPPER_MESSAGES["insecure"]
	assert "isn't available on this connection" in result["message"]
	assert result["return_url"] == f"/orders/{ORDER}"
	assert API_TOKEN not in result["message"]
	assert any("HTTPS" in (row.get("message") or "") for row in site.errors)


def test_localhost_http_can_pay(site):
	_set_request(site, _request(scheme="http", host="localhost:8000"))
	assert request_allows_helcim_pay() is True
	assert checkout_availability(PR)["can_pay"] is True


def test_loopback_http_can_pay(site):
	_set_request(site, _request(scheme="http", host="127.0.0.1:8000"))
	assert checkout_availability(PR)["can_pay"] is True


def test_forwarded_https_can_pay(site):
	_set_request(
		site,
		_request(
			scheme="http",
			host="shop.example.com",
			headers={"X-Forwarded-Proto": "https"},
			is_secure=False,
		),
	)
	assert checkout_availability(PR)["can_pay"] is True


@pytest.mark.parametrize("values", [{"enabled": 0}, {"api_token": ""}])
def test_disabled_or_missing_token_cannot_pay(site, values):
	settings = site.get_single("Helcim Online Settings")
	for field, value in values.items():
		setattr(settings, field, value)
	result = checkout_availability(PR)
	assert result["can_pay"] is False
	assert result["reason"] == "not_configured"
	assert result["message"] == SHOPPER_MESSAGES["not_configured"]
	assert "token" not in result["message"].lower()
	assert API_TOKEN not in str(result)
	assert any("API token" in (row.get("message") or "") or "disabled" in (row.get("message") or "") for row in site.errors)


def test_missing_order_links_to_shop(site):
	site.docs.pop(("Payment Request", PR), None)
	result = checkout_availability(PR)
	assert result["return_url"] == "/shop"
	assert result["return_label"] == "Back to the shop"


def test_page_context_exposes_can_pay_and_reason(site):
	page = _load_page()
	context = page.get_context(Context())
	assert context.payment_request == PR
	assert context.can_pay is True
	assert context.reason == ""
	assert context.return_url == f"/orders/{ORDER}"

	_set_request(site, _request(scheme="http", host="lan-site.local"))
	blocked = page.get_context(Context())
	assert blocked.can_pay is False
	assert blocked.reason == "insecure"
	assert blocked.message == SHOPPER_MESSAGES["insecure"]
	assert API_TOKEN not in blocked.message


def test_initialize_refuses_plain_http(site, monkeypatch):
	calls = []
	monkeypatch.setattr(
		"helcim_integration.api.online.get_client",
		lambda settings=None: calls.append("client") or None,
	)
	_set_request(site, _request(scheme="http", host="10.0.0.8"))
	with pytest.raises(site.ValidationError, match="Could not start"):
		initialize_checkout(PR)
	assert calls == []
	assert any("HTTPS" in (row.get("message") or "") for row in site.errors)


def test_note_unavailable_logs_without_echoing_internals(site):
	result = note_checkout_unavailable("iframe", PR)
	assert result == {"ok": 1}
	assert API_TOKEN not in str(result)
	assert site.errors
	assert "iframe" in site.errors[-1]["message"]
	assert API_TOKEN not in site.errors[-1]["message"]


def test_checkout_template_keeps_fallback_copy():
	html = (PAGE.parent / "helcim_checkout.html").read_text()
	assert "can_pay" in html
	assert "return_label" in html
	assert "secure.helcim.app/helcim-pay/services/start.js" in html
	assert "{% if can_pay %}" in html
	assert "note_checkout_unavailable" in html
	assert "appendHelcimPayIframe" in html
