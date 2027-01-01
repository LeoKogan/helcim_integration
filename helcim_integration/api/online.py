"""HelcimPay.js checkout for Payment Requests.

The API token and the HelcimPay ``secretToken`` stay on the server. The
browser only receives a ``checkoutToken``. Completion verifies the response
hash, amount, and currency, then marks the Payment Request paid through
``on_payment_authorized``.

The browser is only one of three ways a payment gets booked, because a shopper
can close the page right after the card is charged. Helcim's cardTransaction
webhook and the minute sweep find the same payment by the invoice number this
app gave it, and ``book_payment`` books it once, whoever comes first. Before a
new payment window opens, earlier attempts are looked up at Helcim, so nobody
is asked to pay twice.
"""

from __future__ import annotations

import secrets
from typing import Any
from urllib.parse import quote, urlencode

import frappe
from frappe.utils import add_to_date, get_datetime, get_url, now_datetime, time_diff_in_seconds

from helcim_integration.api.client import HelcimAPIError, HelcimClient, HelcimError, money
from helcim_integration.api.helcim_pay import verify_helcim_pay_response
from helcim_integration.api.state import APPROVED, extract_transactions, map_helcim_status
from helcim_integration.gateway import GATEWAY_NAME, SETTINGS_DOCTYPE, register_helcim_gateway

CHECKOUT_DOCTYPE = "Helcim Online Checkout"
SESSION_MINUTES = 60
# A payment can only be made while Helcim's window is valid (60 minutes). Look
# often in that time, then now and then for a day.
SWEEP_FAST_MINUTES = 90
SWEEP_FAST_SECONDS = 120
SWEEP_SLOW_SECONDS = 3600
SWEEP_HOURS = 24
SWEEP_LIMIT = 30
PAYMENT_RECEIVED_MESSAGE = (
	"We received your card payment, but your order isn't updated yet. "
	"Please don't pay again. Contact us if this doesn't change soon."
)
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
	"""A new invoice number for one payment attempt, at most 20 letters and digits.

	The random part keeps two sites that share one Helcim account (a live shop
	and its test copy) from finding each other's payments.
	"""
	cleaned = "".join(ch for ch in (name or "") if ch.isalnum()) or "ORDER"
	return f"{cleaned[-9:]}W{secrets.token_hex(5).upper()}"


def _log(title: str, detail: str) -> None:
	frappe.log_error(title=title, message=detail)


def _settings():
	if not frappe.db.exists("DocType", SETTINGS_DOCTYPE):
		frappe.throw("Helcim online payments are not installed.")
	return frappe.get_single(SETTINGS_DOCTYPE)


def _api_token(settings) -> str:
	"""The shop's own token if there is one, otherwise the register's token for the current mode."""
	shared = "test_api_token" if int(settings.get("test_mode") or 0) else "api_token"
	for fieldname in ("online_api_token", shared):
		token = (settings.get_password(fieldname, raise_exception=False) or "").strip()
		if token:
			return token
	return ""


def is_ready() -> bool:
	"""Whether the online shop can offer Helcim. Other apps may call this."""
	if not frappe.db.exists("DocType", SETTINGS_DOCTYPE):
		return False
	settings = frappe.get_single(SETTINGS_DOCTYPE)
	return bool(int(settings.get("online_enabled") or 0) and _api_token(settings))


def get_client(settings=None) -> HelcimClient:
	settings = settings or _settings()
	token = _api_token(settings)
	if not token:
		raise HelcimError("Helcim online API token is not set.")
	return HelcimClient(token)


def _require_enabled(settings) -> None:
	if not int(settings.get("online_enabled") or 0):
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
			_log("Helcim online checkout unavailable", "Helcim Settings is not installed.")
			return _blocked_checkout("not_configured", name)
		settings = frappe.get_single(SETTINGS_DOCTYPE)
		if not int(settings.get("online_enabled") or 0) or not _api_token(settings):
			_log(
				"Helcim online checkout unavailable",
				"The online shop is disabled in Helcim Settings, or there is no API token.",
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
	if not frappe.db.exists("Payment Request", name):
		frappe.throw("Payment Request was not found.")
	if for_update:
		# Read the row itself under the lock. A plain read after waiting for the
		# lock can still show the state from before another request booked it.
		return frappe.get_doc("Payment Request", name, for_update=True)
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


def get_client_or_throw(settings) -> HelcimClient:
	try:
		return get_client(settings)
	except HelcimError as exc:
		_log("Helcim online initialize failed", str(exc))
		frappe.throw("Could not start the Helcim card payment.")


def _start_session(client, name: str, amount, currency: str):
	"""Ask Helcim for a payment window. Nothing is charged here, so a second try is safe.

	If Helcim refuses our invoice number, the shopper can still pay without one.
	That payment is then only booked from the shopper's browser.
	"""
	number = helcim_invoice_number(name)
	details = {"amount": amount, "currency": currency, "payment_method": "cc"}
	try:
		try:
			return client.initialize_helcim_pay(**details, invoice_number=number), number
		except HelcimAPIError as exc:
			if exc.status_code not in {400, 422}:
				raise
			_log(
				"Helcim refused the online invoice number",
				f"Payment Request {name}: {exc}. The payment window was opened without it.",
			)
			return client.initialize_helcim_pay(**details), ""
	except HelcimError as exc:
		_log("Helcim online initialize failed", str(exc))
		frappe.throw("Could not start the Helcim card payment.")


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

	recovered = _recover_earlier_payment(pr)
	if recovered:
		return client_safe_response(recovered)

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

	response, invoice_number = _start_session(get_client_or_throw(settings), name, amount, currency)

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
			"helcim_invoice_number": invoice_number,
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


def _take_turns(work, attempts: int = 3):
	"""Run ``work`` again when the browser, the webhook or the sweep booked the payment meanwhile.

	MariaDB then refuses to continue on outdated data. Nothing was saved, and
	the next try sees the finished booking.
	"""
	for attempt in range(1, attempts + 1):
		try:
			return work()
		except frappe.QueryDeadlockError:
			frappe.db.rollback()
			if attempt == attempts:
				raise


@frappe.whitelist(allow_guest=True)
def complete_checkout(
	payment_request: str | None = None,
	checkout_token: str | None = None,
	event_message: Any = None,
	**kwargs,
):
	"""Verify the HelcimPay.js result and mark the Payment Request paid once."""
	return _take_turns(lambda: _complete_checkout(payment_request, checkout_token, event_message, **kwargs))


def _complete_checkout(payment_request, checkout_token, event_message, **kwargs):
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

	if status in {"APPROVED", "APPROVAL", "SUCCESS"}:
		# The card was charged, so a refused result below must not lead to a second charge.
		checkout.transaction_id = transaction_id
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

	# Keep the id before booking. If booking fails, a new payment window must not open.
	checkout.transaction_id = transaction_id
	checkout.save(ignore_permissions=True)
	frappe.db.commit()

	redirect_to = book_payment(checkout.name, transaction_id)
	return client_safe_response(
		{
			"status": "Paid",
			"transaction_id": transaction_id,
			"redirect_to": redirect_to,
		}
	)


def book_payment(checkout_name: str, transaction_id: str) -> str:
	"""Mark the Payment Request paid for one approved payment, once. Returns where to send the shopper.

	The amount, currency and approval are checked by the caller.
	"""
	name = frappe.db.get_value(CHECKOUT_DOCTYPE, checkout_name, "payment_request")
	# Everyone locks the Payment Request first, so the browser, the webhook and the sweep take turns.
	pr = _load_payment_request(name, for_update=True)
	checkout = frappe.get_doc(CHECKOUT_DOCTYPE, checkout_name, for_update=True)
	if (pr.get("status") or "") == "Paid":
		booked = str(pr.get("helcim_transaction_id") or "")
		if booked != transaction_id:
			_flag_payment(
				checkout,
				transaction_id,
				f"The shopper paid by card for {name}, which was already paid. Refund this payment in Helcim.",
			)
			return _paid_redirect(pr)
		redirect_to = _paid_redirect(pr)
	else:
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
		_store_transaction_ids(pr, transaction_id)
	checkout.status = "Completed"
	checkout.transaction_id = transaction_id
	checkout.error_message = ""
	checkout.save(ignore_permissions=True)
	clear_orphan_flag(transaction_id, name)
	frappe.db.commit()
	return redirect_to


def _flag_payment(checkout, transaction_id: str, reason: str) -> None:
	"""A real charge that can't be booked. Keep it on the checkout and tell a manager once."""
	if checkout.get("status") == "Failed" and checkout.get("error_message") == reason:
		return
	checkout.status = "Failed"
	checkout.transaction_id = transaction_id
	checkout.error_message = reason
	checkout.save(ignore_permissions=True)
	_log("Helcim online payment needs review", f"{checkout.name}, Helcim transaction {transaction_id}: {reason}")
	frappe.db.commit()


def clear_orphan_flag(transaction_id: str, payment_request: str) -> None:
	"""A webhook that came first may have recorded this online payment as an unknown charge."""
	name = frappe.db.get_value(
		"Helcim Transaction",
		{"transaction_id": transaction_id, "orphan_approval": 1, "invoice": ["is", "not set"]},
		"name",
	)
	if name:
		frappe.db.set_value(
			"Helcim Transaction",
			name,
			{
				"orphan_approval": 0,
				"reconciliation_status": "Matched",
				"reconciliation_note": f"Online payment for {payment_request}.",
				"error_message": "",
			},
		)


def find_checkout(remote: dict) -> str | None:
	"""The online attempt behind a Helcim transaction, by its id or by our invoice number."""
	for fieldname, value in (
		("transaction_id", remote.get("transactionId")),
		("helcim_invoice_number", remote.get("invoiceNumber")),
	):
		if value:
			name = frappe.db.get_value(CHECKOUT_DOCTYPE, {fieldname: str(value)}, "name")
			if name:
				return name
	return None


def apply_remote_payment(checkout_name: str, remote: dict) -> bool:
	"""Book a purchase read from Helcim itself. True when Helcim approved it."""
	return _take_turns(lambda: _apply_remote_payment(checkout_name, remote))


def _apply_remote_payment(checkout_name: str, remote: dict) -> bool:
	if str(remote.get("type") or "purchase").lower() != "purchase":
		return False
	if map_helcim_status(remote.get("status")) != APPROVED:
		return False
	transaction_id = str(remote.get("transactionId") or "").strip()
	if not transaction_id:
		return False
	checkout = frappe.get_doc(CHECKOUT_DOCTYPE, checkout_name)
	known = str(checkout.get("transaction_id") or "")
	if checkout.get("status") == "Completed" and known == transaction_id:
		return True
	problem = ""
	if known and known != transaction_id:
		problem = f"Helcim has a second payment ({transaction_id}) for this attempt, besides {known}."
	elif money(remote.get("amount") or 0) != money(checkout.get("amount") or 0):
		problem = "The amount paid at Helcim is not the amount of this payment attempt."
	elif str(remote.get("currency") or "").upper() != (checkout.get("currency") or "CAD").upper():
		problem = "The currency paid at Helcim is not the currency of this payment attempt."
	else:
		pr = _load_payment_request(checkout.payment_request)
		if int(pr.get("docstatus") or 0) != 1:
			problem = f"The card was charged, but {checkout.payment_request} is cancelled."
		elif (pr.get("status") or "") != "Paid" and money(pr.get("grand_total") or 0) != money(checkout.amount):
			problem = f"The card was charged, but the amount of {checkout.payment_request} has changed."
	if problem:
		if checkout.get("status") == "Completed":
			_log("Helcim online payment needs review", f"{checkout.name}: {problem}")
		else:
			_flag_payment(checkout, transaction_id, problem)
		return True
	book_payment(checkout_name, transaction_id)
	return True


def _lookup_clients(settings) -> list[HelcimClient]:
	"""The shop's token first. A token without General Read can't look payments up, so then the register's."""
	clients, tokens = [], set()
	shared = "test_api_token" if int(settings.get("test_mode") or 0) else "api_token"
	try:
		clients.append(get_client(settings))
		tokens.add(_api_token(settings))
	except HelcimError:
		pass
	other = (settings.get_password(shared, raise_exception=False) or "").strip()
	if other and other not in tokens:
		clients.append(HelcimClient(other))
	return clients


def _ask_helcim(settings, ask) -> list[dict]:
	"""Transactions from the first token that has any. Raises when no token could look."""
	error, answered = None, False
	for client in _lookup_clients(settings):
		try:
			rows = extract_transactions(ask(client).data)
		except HelcimAPIError as exc:
			if exc.status_code == 404:
				answered = True
			else:
				error = exc
			continue
		answered = True
		if rows:
			return rows
	if answered:
		return []
	raise error or HelcimError("Helcim online API token is not set.")


def fetch_transaction(transaction_id: str) -> dict | None:
	rows = _ask_helcim(_settings(), lambda client: client.get_card_transaction(transaction_id))
	return rows[0] if rows else None


def _find_payment(settings, checkout) -> dict | None:
	"""The approved payment for one attempt, or None when Helcim has none."""
	known = str(checkout.get("transaction_id") or "")
	if known:
		rows = _ask_helcim(settings, lambda client: client.get_card_transaction(known))
	else:
		number = checkout.get("helcim_invoice_number")
		if not number:
			return None
		rows = _ask_helcim(settings, lambda client: client.list_card_transactions(invoice_number=number))
		rows = [row for row in rows if str(row.get("invoiceNumber") or "") == number]
	for row in rows:
		if map_helcim_status(row.get("status")) == APPROVED and str(row.get("type") or "purchase").lower() == "purchase":
			return row
	return None


def _recover_earlier_payment(pr) -> dict[str, Any] | None:
	"""Before a new payment window opens, book a payment that an earlier one already took."""
	name = pr.name
	settings = _settings()
	rows = frappe.get_all(
		CHECKOUT_DOCTYPE,
		filters={"payment_request": name, "status": ["!=", "Completed"]},
		fields=["name", "helcim_invoice_number", "transaction_id"],
		order_by="creation desc",
		limit=10,
	)
	for row in rows:
		charged = bool(row.get("transaction_id"))
		try:
			remote = _find_payment(settings, row)
			if remote:
				charged = True
				apply_remote_payment(row["name"], remote)
		except Exception as exc:  # noqa: BLE001 - a charge we know of must still stop a second one
			frappe.db.rollback()
			_log("Helcim online payment check failed", f"Payment Request {name}: {exc}")
		if not charged:
			continue
		pr = _load_payment_request(name, for_update=True)
		frappe.db.commit()
		if (pr.get("status") or "") == "Paid":
			return {"already_paid": 1, "redirect_to": _paid_redirect(pr)}
		return {"payment_received": 1, "message": PAYMENT_RECEIVED_MESSAGE}
	return None


def sweep_checkouts() -> None:
	"""Run every minute: book payments whose browser never came back."""
	current = now_datetime()
	rows = frappe.get_all(
		CHECKOUT_DOCTYPE,
		filters={"status": "Initialized", "helcim_invoice_number": ["is", "set"]},
		fields=["name", "creation", "last_checked_at", "helcim_invoice_number", "transaction_id", "error_message"],
		order_by="last_checked_at asc",
		limit=200,
	)
	settings = None
	checked = 0
	for row in rows:
		age = time_diff_in_seconds(current, get_datetime(row.get("creation")))
		since = time_diff_in_seconds(current, get_datetime(row.get("last_checked_at") or row.get("creation")))
		if since < (SWEEP_FAST_SECONDS if age < SWEEP_FAST_MINUTES * 60 else SWEEP_SLOW_SECONDS):
			continue
		if checked >= SWEEP_LIMIT:
			break
		checked += 1
		settings = settings or _settings()
		values: dict[str, Any] = {"last_checked_at": current}
		try:
			remote = _find_payment(settings, row)
		except HelcimError as exc:
			message = str(exc)[:140]
			if row.get("error_message") != message:
				_log("Helcim online payment check failed", f"{row['name']}: {exc}")
			frappe.db.set_value(CHECKOUT_DOCTYPE, row["name"], {**values, "error_message": message})
			frappe.db.commit()
			continue
		if not remote and age > SWEEP_HOURS * 3600 and not row.get("transaction_id"):
			values["status"] = "Expired"
		frappe.db.set_value(CHECKOUT_DOCTYPE, row["name"], values)
		frappe.db.commit()
		if not remote:
			continue
		try:
			apply_remote_payment(row["name"], remote)
		except Exception as exc:  # noqa: BLE001 - one payment must not stop the sweep
			frappe.db.rollback()
			_log("Helcim online payment not booked", f"{row['name']}: {exc}")
			frappe.db.commit()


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
