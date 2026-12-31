"""HelcimPay.js checkout for Payment Requests.

The API token and the HelcimPay ``secretToken`` stay on the server. The
browser only receives a ``checkoutToken``. Completion verifies the response
hash, amount, and currency, then marks the Payment Request paid through
``on_payment_authorized``.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote, urlencode

import frappe
from frappe.utils import add_to_date, get_url, now_datetime

from helcim_integration.api.client import HelcimAPIError, HelcimClient, HelcimError, money
from helcim_integration.api.helcim_pay import verify_helcim_pay_response
from helcim_integration.gateway import GATEWAY_NAME, SETTINGS_DOCTYPE, register_helcim_gateway

CHECKOUT_DOCTYPE = "Helcim Online Checkout"
SESSION_MINUTES = 60
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
SHOPPER_MESSAGES = {
	"insecure": (
		"Online card payment isn't available on this connection. "
		"Please contact us or pay in store."
	),
	"not_configured": (
		"Online card payment isn't available right now. "
		"Please contact us or pay in store."
	),
	"unavailable": (
		"We couldn't open the card payment window. "
		"Please contact us or pay in store."
	),
}
CLIENT_UNAVAILABLE_REASONS = {
	"script": "HelcimPay.js script did not load",
	"timeout": "Helcim checkout initialization timed out",
	"iframe": "Helcim payment iframe did not load",
	"initialize": "Helcim checkout initialization failed",
	"insecure": "Checkout page is not served over HTTPS",
}


def _webshop_return_url(pr) -> str | None:
	"""Thank-you page set by the online shop checkout, if this request came from it."""
	try:
		if frappe.get_meta("Payment Request").has_field("webshop_return_url"):
			url = frappe.db.get_value("Payment Request", pr.name, "webshop_return_url")
			if url and str(url).startswith("/"):
				return get_url(url)
	except Exception:
		return None
	return None


def helcim_invoice_number(name: str) -> str:
	"""Helcim rejects some invoice numbers (HTTP 400 "Invalid Invoice Number").

	Payment Request names such as ACC-PRQ-2026-00004 are sent without hyphens,
	the same way the POS builds its Helcim invoice numbers, and kept to 20 characters.
	"""
	cleaned = "".join(ch for ch in (name or "") if ch.isalnum()) or "ORDER"
	return cleaned[-20:]


def _log(title: str, detail: str) -> None:
	frappe.log_error(title=title, message=detail)


def _settings():
	if not frappe.db.exists("DocType", SETTINGS_DOCTYPE):
		frappe.throw("Helcim online payments are not installed.")
	return frappe.get_single(SETTINGS_DOCTYPE)


def _api_token(settings) -> str:
	token = ""
	if hasattr(settings, "get_password"):
		token = settings.get_password("api_token", raise_exception=False) or ""
	return (token or settings.get("api_token") or "").strip()


def get_client(settings=None) -> HelcimClient:
	settings = settings or _settings()
	token = _api_token(settings)
	if not token:
		raise HelcimError("Helcim online API token is not set.")
	return HelcimClient(token)


def _require_enabled(settings) -> None:
	if not int(settings.get("enabled") or 0):
		frappe.throw("Helcim online card payments are not enabled.")
	if not _api_token(settings):
		frappe.throw("Helcim online API token is not set.")


def _current_request():
	request = getattr(frappe, "request", None)
	if request is None:
		local = getattr(frappe, "local", None)
		request = getattr(local, "request", None) if local is not None else None
	return request


def _request_header(request, name: str) -> str:
	headers = getattr(request, "headers", None) or {}
	getter = getattr(headers, "get", None)
	if not callable(getter):
		return ""
	return str(getter(name) or getter(name.lower()) or getter(name.title()) or "")


def _hostname(host: str) -> str:
	text = (host or "").strip().lower()
	if text.startswith("["):
		end = text.find("]")
		if end != -1:
			return text[1:end]
	if text.count(":") == 1:
		return text.split(":", 1)[0]
	return text


def request_allows_helcim_pay(request=None) -> bool:
	"""HelcimPay.js needs HTTPS, except on localhost for a developer machine."""
	request = request if request is not None else _current_request()
	if request is None:
		return True
	forwarded = _request_header(request, "X-Forwarded-Proto").split(",")[0].strip().lower()
	scheme = forwarded or str(getattr(request, "scheme", "") or "").strip().lower()
	if not scheme and getattr(request, "is_secure", False):
		scheme = "https"
	host = (
		_request_header(request, "X-Forwarded-Host").split(",")[0].strip()
		or str(getattr(request, "host", "") or "")
		or _request_header(request, "Host")
	)
	if scheme == "https":
		return True
	return _hostname(host) in LOCAL_HOSTS


def checkout_return_link(payment_request: str | None = None) -> tuple[str, str]:
	"""Shopper link back to the sales order, or to the shop."""
	name = (payment_request or "").strip()
	if name:
		try:
			if frappe.db.exists("Payment Request", name):
				reference = frappe.db.get_value("Payment Request", name, "reference_name")
				doctype = frappe.db.get_value("Payment Request", name, "reference_doctype")
				if reference and (not doctype or doctype == "Sales Order"):
					return f"/orders/{quote(str(reference), safe='')}", "Back to your order"
		except Exception:
			_log(
				"Helcim online checkout return link",
				f"Could not resolve a return link for Payment Request {name}.",
			)
	return "/shop", "Back to the shop"


def _blocked_checkout(reason: str, payment_request: str | None = None) -> dict[str, Any]:
	return_url, return_label = checkout_return_link(payment_request)
	return {
		"can_pay": False,
		"reason": reason,
		"message": SHOPPER_MESSAGES.get(reason) or SHOPPER_MESSAGES["unavailable"],
		"return_url": return_url,
		"return_label": return_label,
		"unavailable_message": SHOPPER_MESSAGES["unavailable"],
		"insecure_message": SHOPPER_MESSAGES["insecure"],
	}


def checkout_availability(payment_request: str | None = None) -> dict[str, Any]:
	"""Server-side flags for the checkout page. Never includes tokens or internals."""
	name = (payment_request or "").strip()
	return_url, return_label = checkout_return_link(name)
	ready = {
		"can_pay": True,
		"reason": "",
		"message": "",
		"return_url": return_url,
		"return_label": return_label,
		"unavailable_message": SHOPPER_MESSAGES["unavailable"],
		"insecure_message": SHOPPER_MESSAGES["insecure"],
	}
	try:
		if not request_allows_helcim_pay():
			request = _current_request()
			scheme = str(getattr(request, "scheme", "") or "") if request is not None else ""
			host = str(getattr(request, "host", "") or "") if request is not None else ""
			_log(
				"Helcim online checkout unavailable",
				f"Checkout page is not served over HTTPS. scheme={scheme or '(unknown)'} host={host or '(unknown)'}",
			)
			return _blocked_checkout("insecure", name)
		if not frappe.db.exists("DocType", SETTINGS_DOCTYPE):
			_log("Helcim online checkout unavailable", "Helcim Online Settings is not installed.")
			return _blocked_checkout("not_configured", name)
		settings = frappe.get_single(SETTINGS_DOCTYPE)
		if not int(settings.get("enabled") or 0) or not _api_token(settings):
			_log(
				"Helcim online checkout unavailable",
				"Helcim Online Settings is disabled or missing its API token.",
			)
			return _blocked_checkout("not_configured", name)
	except Exception:
		_log(
			"Helcim online checkout unavailable",
			frappe.get_traceback() if hasattr(frappe, "get_traceback") else "availability check failed",
		)
		return _blocked_checkout("not_configured", name)
	return ready


def _payment_request_name(payment_request: str | None = None, **kwargs) -> str:
	name = (
		payment_request
		or kwargs.get("reference_docname")
		or kwargs.get("order_id")
		or ""
	).strip()
	if not name:
		frappe.throw("A Payment Request is required.")
	return name


def _load_payment_request(name: str, *, for_update: bool = False):
	if for_update:
		frappe.db.get_value("Payment Request", name, "name", for_update=True)
	if not frappe.db.exists("Payment Request", name):
		frappe.throw("Payment Request was not found.")
	return frappe.get_doc("Payment Request", name)


def _assert_payable(pr, settings) -> None:
	if (pr.get("payment_gateway") or "") not in ("", GATEWAY_NAME):
		frappe.throw("This Payment Request is not for Helcim.")
	if int(pr.get("docstatus") or 0) != 1:
		frappe.throw("This Payment Request is not submitted.")
	currency = (pr.get("currency") or "").upper()
	configured = (settings.get("currency") or "CAD").upper()
	if currency != configured:
		frappe.throw(
			f"Please select another payment method. Helcim online payments use currency '{configured}'."
		)
	amount = money(pr.get("grand_total") or 0)
	if amount <= 0:
		frappe.throw("Payment Request amount must be greater than zero.")


def _success_redirect(pr) -> str:
	redirect_to = None
	shop_return = _webshop_return_url(pr)
	try:
		redirect_to = pr.run_method("on_payment_authorized", "Completed")
	except Exception:
		_log("Helcim online payment authorization", frappe.get_traceback() if hasattr(frappe, "get_traceback") else "authorization failed")
	if shop_return:
		return shop_return
	if redirect_to:
		return redirect_to
	query = urlencode(
		{
			"doctype": "Payment Request",
			"docname": pr.name,
		}
	)
	return get_url(f"/payment-success?{query}")


def _store_transaction_ids(pr, transaction_id: str) -> None:
	if not transaction_id:
		return
	if frappe.get_meta("Payment Request").has_field("helcim_transaction_id"):
		frappe.db.set_value("Payment Request", pr.name, "helcim_transaction_id", transaction_id)
		pr.helcim_transaction_id = transaction_id
	entries = frappe.get_all(
		"Payment Entry",
		filters={"reference_no": pr.name},
		fields=["name"],
		limit=5,
	)
	# Payment Request sets Payment Entry.reference_no to the Payment Request name.
	# Also match Payment Entry Reference rows when present.
	if not entries:
		entries = frappe.get_all(
			"Payment Entry Reference",
			filters={"payment_request": pr.name},
			fields=["parent as name"],
			limit=5,
		)
	for row in entries:
		pe_name = row.get("name") if isinstance(row, dict) else row
		if not pe_name:
			continue
		if frappe.get_meta("Payment Entry").has_field("helcim_transaction_id"):
			frappe.db.set_value("Payment Entry", pe_name, "helcim_transaction_id", transaction_id)
		frappe.db.set_value("Payment Entry", pe_name, "reference_no", transaction_id)


def _latest_checkout(payment_request: str, checkout_token: str | None = None):
	filters: dict[str, Any] = {"payment_request": payment_request}
	if checkout_token:
		filters["checkout_token"] = checkout_token
	rows = frappe.get_all(
		CHECKOUT_DOCTYPE,
		filters=filters,
		fields=["name", "status", "checkout_token", "amount", "currency", "expires_at", "transaction_id"],
		order_by="creation desc",
		limit=1,
	)
	if not rows:
		return None
	return frappe.get_doc(CHECKOUT_DOCTYPE, rows[0]["name"])


def _checkout_secret(checkout) -> str:
	if hasattr(checkout, "get_password"):
		secret = checkout.get_password("secret_token", raise_exception=False) or ""
		if secret:
			return secret
	return (checkout.get("secret_token") or "").strip()


def _session_expired(checkout) -> bool:
	expires = checkout.get("expires_at")
	if not expires:
		return False
	try:
		return frappe.utils.get_datetime(expires) <= now_datetime()
	except Exception:
		return False


@frappe.whitelist(allow_guest=True)
def initialize_checkout(payment_request: str | None = None, **kwargs):
	"""Start a HelcimPay.js session. Returns only the checkoutToken."""
	if not request_allows_helcim_pay():
		request = _current_request()
		scheme = str(getattr(request, "scheme", "") or "") if request is not None else ""
		host = str(getattr(request, "host", "") or "") if request is not None else ""
		_log(
			"Helcim online initialize refused",
			f"Checkout is not served over HTTPS. scheme={scheme or '(unknown)'} host={host or '(unknown)'}",
		)
		frappe.throw("Could not start the Helcim card payment.")
	register_helcim_gateway()
	settings = _settings()
	_require_enabled(settings)
	name = _payment_request_name(payment_request, **kwargs)
	pr = _load_payment_request(name, for_update=True)

	if (pr.get("status") or "") == "Paid":
		return client_safe_response(
			{
				"already_paid": 1,
				"redirect_to": _paid_redirect(pr),
			}
		)

	_assert_payable(pr, settings)
	amount = money(pr.get("grand_total"))
	currency = (pr.get("currency") or settings.currency or "CAD").upper()

	existing = _latest_checkout(name)
	if (
		existing
		and existing.get("status") == "Initialized"
		and not _session_expired(existing)
		and money(existing.get("amount")) == amount
		and (existing.get("currency") or "").upper() == currency
		and existing.get("checkout_token")
	):
		return client_safe_response({"checkout_token": existing.checkout_token})

	try:
		response = get_client(settings).initialize_helcim_pay(
			amount=amount,
			currency=currency,
			payment_method="cc",
		)
	except (HelcimAPIError, HelcimError) as exc:
		_log("Helcim online initialize failed", str(exc))
		frappe.throw("Could not start the Helcim card payment.")

	data = response.data if isinstance(response.data, dict) else {}
	checkout_token = str(data.get("checkoutToken") or "").strip()
	secret_token = str(data.get("secretToken") or "").strip()
	if not checkout_token or not secret_token:
		_log("Helcim online initialize failed", "Helcim did not return checkout tokens.")
		frappe.throw("Could not start the Helcim card payment.")

	checkout = frappe.get_doc(
		{
			"doctype": CHECKOUT_DOCTYPE,
			"status": "Initialized",
			"payment_request": name,
			"amount": amount,
			"currency": currency,
			"checkout_token": checkout_token,
			"secret_token": secret_token,
			"expires_at": add_to_date(now_datetime(), minutes=SESSION_MINUTES),
		}
	)
	checkout.insert(ignore_permissions=True)
	frappe.db.commit()
	return client_safe_response({"checkout_token": checkout_token})


def _paid_redirect(pr) -> str:
	# Already paid: do not call on_payment_authorized again.
	shop_return = _webshop_return_url(pr)
	if shop_return:
		return shop_return
	try:
		cart_settings = frappe.get_doc("Webshop Settings")
		if cart_settings.get("enabled"):
			success_url = cart_settings.get("payment_success_url")
			mapped = {
				"Orders": "/orders",
				"Invoices": "/invoices",
				"My Account": "/me",
			}.get(success_url, None)
			if mapped:
				return get_url(mapped)
			if pr.get("reference_name"):
				return get_url("/orders/{0}".format(pr.reference_name))
	except Exception:
		pass
	query = urlencode({"doctype": "Payment Request", "docname": pr.name})
	return get_url(f"/payment-success?{query}")


@frappe.whitelist(allow_guest=True)
def complete_checkout(
	payment_request: str | None = None,
	checkout_token: str | None = None,
	event_message: Any = None,
	**kwargs,
):
	"""Verify the HelcimPay.js result and mark the Payment Request paid once."""
	settings = _settings()
	_require_enabled(settings)
	name = _payment_request_name(payment_request, **kwargs)
	token = (checkout_token or kwargs.get("checkoutToken") or "").strip()
	pr = _load_payment_request(name, for_update=True)

	if (pr.get("status") or "") == "Paid":
		return client_safe_response(
			{
				"status": "Paid",
				"already_paid": 1,
				"redirect_to": _paid_redirect(pr),
			}
		)

	_assert_payable(pr, settings)
	checkout = _latest_checkout(name, token or None)
	if checkout is None:
		frappe.throw("No Helcim checkout session was found for this Payment Request.")
	if token and checkout.get("checkout_token") != token:
		frappe.throw("This Helcim checkout session does not match.")
	if checkout.get("status") == "Completed":
		# Session already booked; Payment Request should already be Paid.
		pr = _load_payment_request(name, for_update=True)
		if (pr.get("status") or "") == "Paid":
			return client_safe_response(
				{"status": "Paid", "already_paid": 1, "redirect_to": _paid_redirect(pr)}
			)

	secret = _checkout_secret(checkout)
	try:
		data = verify_helcim_pay_response(event_message, secret)
	except Exception:
		checkout.status = "Failed"
		checkout.error_message = "The Helcim payment response could not be verified."
		checkout.save(ignore_permissions=True)
		_log(
			"Helcim online hash verification failed",
			f"Payment Request {name} checkout {checkout.name}",
		)
		frappe.throw("The card payment could not be verified.")

	paid_amount = money(data.get("amount") or 0)
	expected_amount = money(pr.get("grand_total") or checkout.get("amount") or 0)
	paid_currency = str(data.get("currency") or "").upper()
	expected_currency = (pr.get("currency") or checkout.get("currency") or "CAD").upper()
	status = str(data.get("status") or "").upper()
	transaction_id = str(data.get("transactionId") or "").strip()

	if paid_amount != expected_amount:
		_reject(checkout, name, "amount mismatch")
		frappe.throw("The paid amount does not match this Payment Request.")
	if paid_currency != expected_currency:
		_reject(checkout, name, "currency mismatch")
		frappe.throw("The paid currency does not match this Payment Request.")
	if status not in {"APPROVED", "APPROVAL", "SUCCESS"}:
		_reject(checkout, name, "not approved")
		frappe.throw("Helcim did not approve this card payment.")
	if not transaction_id:
		_reject(checkout, name, "missing transaction id")
		frappe.throw("Helcim did not return a transaction id.")

	# Re-read under the same lock so a second submit cannot pay twice.
	pr = _load_payment_request(name, for_update=True)
	if (pr.get("status") or "") == "Paid":
		checkout.status = "Completed"
		checkout.transaction_id = checkout.get("transaction_id") or transaction_id
		checkout.save(ignore_permissions=True)
		frappe.db.commit()
		return client_safe_response(
			{"status": "Paid", "already_paid": 1, "redirect_to": _paid_redirect(pr)}
		)

	redirect_to = _success_redirect(pr)
	pr = _load_payment_request(name, for_update=True)
	if (pr.get("status") or "") != "Paid":
		_log(
			"Helcim online payment not booked",
			f"Payment Request {name} was verified at Helcim but was not marked Paid.",
		)
		frappe.throw(
			"Helcim approved the card, but this Payment Request was not marked paid. Ask a manager to check the payment before trying again."
		)
	checkout.status = "Completed"
	checkout.transaction_id = transaction_id
	checkout.error_message = ""
	checkout.save(ignore_permissions=True)
	_store_transaction_ids(pr, transaction_id)
	frappe.db.commit()
	return client_safe_response(
		{
			"status": "Paid",
			"transaction_id": transaction_id,
			"redirect_to": redirect_to,
		}
	)


def _reject(checkout, payment_request: str, reason: str) -> None:
	checkout.status = "Failed"
	checkout.error_message = reason
	checkout.save(ignore_permissions=True)
	_log("Helcim online payment rejected", f"Payment Request {payment_request}: {reason}")
	frappe.db.commit()


def client_safe_response(payload: dict[str, Any]) -> dict[str, Any]:
	"""Drop secrets that must never reach the browser."""
	blocked = {"secret_token", "secretToken", "api_token", "api-token"}
	return {key: value for key, value in (payload or {}).items() if key not in blocked}


@frappe.whitelist(allow_guest=True)
def note_checkout_unavailable(reason: str | None = None, payment_request: str | None = None, **kwargs):
	"""Record a shopper-side checkout failure. The browser never sends internals."""
	code = (reason or kwargs.get("unavailable_reason") or "").strip().lower()
	detail = CLIENT_UNAVAILABLE_REASONS.get(code, "Helcim checkout was unavailable")
	name = (payment_request or kwargs.get("reference_docname") or "").strip()
	_log("Helcim online checkout unavailable", f"{detail}. Payment Request {name or '(none)'}")
	return client_safe_response({"ok": 1})
