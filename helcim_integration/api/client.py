"""Frappe-free client for Helcim API v2.

The Payment Hardware API (Smart Terminal / Card Reader) and the Payment API
(refund and reverse) both use this module. It does not import Frappe, read
site config, or log the API token. Callers pass the token in from Helcim
Settings.

Host: https://api.helcim.com/v2, for live and developer test accounts alike. The
API token decides which account is used. Helcim's OpenAPI file also lists
api.helcim.test, but ".test" names do not exist on the public internet, and
Helcim's guides send test accounts to api.helcim.com.

Hardware purchase, ping, and in-person debit refund return 202 Accepted when
the device accepted the request. That is not a payment approval. Payment API
refund and reverse require an ``idempotency-key`` of 25-36 characters from
``[A-Za-z0-9_-]``. Hardware calls do not document that header, so this client
does not send it for them.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import requests

PROD_BASE_URL = "https://api.helcim.com/v2"
TEST_BASE_URL = PROD_BASE_URL

# Hardware device codes are four alphanumeric characters (for example AB12).
DEVICE_CODE_RE = re.compile(r"^[A-Za-z0-9]{4}$")
IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{25,36}$")
TRANSACTION_ID_RE = re.compile(r"^[0-9]{1,20}$")
INVOICE_NUMBER_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")

_SECRET_MARKERS = ("api-token", "api_token", "verifier", "password", "secret")


class HelcimError(Exception):
	"""Base error for the Helcim client. ``str(exc)`` is safe to show a cashier."""


class HelcimAPIError(HelcimError):
	"""Helcim responded with an HTTP error, or the request never completed."""

	def __init__(self, message: str, *, status_code: int | None = None, body: Any = None):
		super().__init__(message)
		self.status_code = status_code
		self.body = body


@dataclass
class HelcimResponse:
	"""Successful Helcim response. ``data`` is None when the body is empty (typical of 202)."""

	status_code: int
	data: Any
	text: str
	headers: Mapping[str, str]


def money(amount: Any) -> float:
	"""Round a currency amount to two decimal places without binary float drift."""
	quantized = Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
	return float(quantized)


def generate_idempotency_key() -> str:
	"""Return a 36-character key Helcim will accept on refund and reverse.

	UUID4 is 36 characters of hex and hyphens, inside the documented 25-36
	window. Keys expire at Helcim after five minutes.
	"""
	return str(uuid.uuid4())


def validate_idempotency_key(key: str | None) -> str:
	"""Reject missing or malformed idempotency keys before they are sent."""
	if not key or not IDEMPOTENCY_KEY_RE.fullmatch(key):
		raise HelcimError(
			"Helcim refund and reverse require an idempotency-key of "
			"25 to 36 characters (letters, numbers, hyphen, underscore)."
		)
	return key


def validate_device_code(device_code: str) -> str:
	"""Reject anything that is not a 4-character device code before it is placed in a URL."""
	code = (device_code or "").strip()
	if not DEVICE_CODE_RE.fullmatch(code):
		raise HelcimError("Helcim device code must be exactly 4 letters or numbers.")
	return code


def friendly_status_message(status_code: int) -> str:
	"""Cashier-facing text for the HTTP statuses Helcim documents."""
	if status_code in (401, 403):
		return (
			"Helcim rejected the API token or it does not have permission. "
			"Refund and reverse need Transaction Processing set to Admin."
		)
	if status_code == 404:
		return "Helcim could not find that device or transaction. Check the device code."
	if status_code == 409:
		return "The terminal is off, asleep, not logged in, or not in Paired mode."
	if status_code >= 500:
		return "Helcim returned a server error. The charge may not have started. Recheck before trying again."
	return f"Helcim returned HTTP {status_code}."


def redact_text(text: str, *secrets: str) -> str:
	"""Remove token material from text that might be stored or shown."""
	cleaned = text or ""
	for secret in secrets:
		if secret:
			cleaned = cleaned.replace(secret, "[redacted]")
	return cleaned


def _error_detail(data: Any) -> str:
	if isinstance(data, dict):
		errors = data.get("errors")
		if isinstance(errors, list) and errors:
			return "; ".join(str(item) for item in errors[:5])
		if isinstance(errors, str) and errors:
			return errors
		message = data.get("message") or data.get("error")
		if message:
			return str(message)
	return ""


class HelcimClient:
	"""Small wrapper around ``requests``. Pass a ``session`` in tests."""

	def __init__(
		self,
		api_token: str,
		*,
		test_mode: bool = False,
		timeout: float = 30,
		session: Any = None,
	):
		token = (api_token or "").strip()
		if not token:
			raise HelcimError("Helcim API token is not set.")
		self.api_token = token
		self.base_url = TEST_BASE_URL if test_mode else PROD_BASE_URL
		self.timeout = timeout
		self.session = session or requests.Session()

	def request(
		self,
		method: str,
		path: str,
		*,
		json_body: Any = None,
		params: Mapping[str, Any] | None = None,
		idempotency_key: str | None = None,
		timeout: float | None = None,
		expected_statuses: tuple[int, ...] = (),
	) -> HelcimResponse:
		"""Perform one Helcim call.

		4xx and 5xx raise ``HelcimAPIError`` unless listed in ``expected_statuses``.
		The API token is sent only in the ``api-token`` header.
		"""
		if not path.startswith("/"):
			raise HelcimError("Helcim path must start with /.")
		url = f"{self.base_url}{path}"
		headers = {
			"accept": "application/json",
			"content-type": "application/json",
			"api-token": self.api_token,
		}
		if idempotency_key:
			headers["idempotency-key"] = validate_idempotency_key(idempotency_key)

		try:
			response = self.session.request(
				method.upper(),
				url,
				headers=headers,
				json=json_body,
				params=dict(params) if params else None,
				timeout=timeout if timeout is not None else self.timeout,
			)
		except requests.Timeout as exc:
			raise HelcimAPIError(
				"Helcim did not answer before the HTTP timeout. Recheck this attempt before charging again.",
				status_code=None,
			) from exc
		except requests.RequestException as exc:
			raise HelcimAPIError(
				"Could not reach Helcim. Recheck this attempt before charging again.",
				status_code=None,
			) from exc

		text = redact_text(getattr(response, "text", "") or "", self.api_token)
		data = _parse_json(getattr(response, "text", "") or "")
		status_code = int(response.status_code)
		if status_code >= 400 and status_code not in expected_statuses:
			detail = redact_text(_error_detail(data) or text[:300], self.api_token)
			message = friendly_status_message(status_code)
			if detail and not _looks_secret(detail):
				message = f"{message} ({detail[:240]})"
			raise HelcimAPIError(message, status_code=status_code, body=data if isinstance(data, dict) else None)

		return HelcimResponse(
			status_code=status_code,
			data=data,
			text=text[:4000],
			headers=dict(getattr(response, "headers", {}) or {}),
		)

	def connection_test(self) -> HelcimResponse:
		"""``GET /connection-test``. A 200 means the token was accepted."""
		return self.request("GET", "/connection-test", expected_statuses=(200,))

	def ping_device(self, device_code: str) -> HelcimResponse:
		"""``GET /devices/{code}/ping``. 202 means the device displayed the ping."""
		code = validate_device_code(device_code)
		return self.request("GET", f"/devices/{code}/ping")

	def initialize_helcim_pay(
		self,
		*,
		amount: Any,
		currency: str,
		invoice_number: str | None = None,
		payment_method: str = "cc",
		description: str = "Online order",
	) -> HelcimResponse:
		"""``POST /helcim-pay/initialize``. Returns checkoutToken and secretToken.

		Must be called from the server. The secretToken stays on the server and
		is used later to verify the HelcimPay.js response hash. Card payments
		only (``paymentMethod`` ``cc``).

		``invoice_number`` is a new number of ours. It goes in ``invoiceRequest``,
		which creates that invoice when the card is approved. The plain
		``invoiceNumber`` field only accepts an invoice Helcim already has. The
		line items must add up to the amount.
		"""
		body: dict[str, Any] = {
			"paymentType": "purchase",
			"amount": money(amount),
			"currency": (currency or "CAD").upper(),
			"paymentMethod": payment_method or "cc",
		}
		if invoice_number:
			body["invoiceRequest"] = {
				"invoiceNumber": _require_invoice_number(invoice_number),
				"lineItems": [{"description": description, "quantity": 1, "price": money(amount)}],
			}
		return self.request("POST", "/helcim-pay/initialize", json_body=body)

	def start_purchase(
		self,
		device_code: str,
		*,
		currency: str,
		transaction_amount: Any,
		invoice_number: str,
		customer_code: str | None = None,
	) -> HelcimResponse:
		"""``POST /devices/{code}/payment/purchase``.

		202 means the reader was asked to take payment. Do not read approval
		from this response. Helcim documents no response body for 202, and
		this call does not send ``idempotency-key``.
		"""
		code = validate_device_code(device_code)
		invoice = _require_invoice_number(invoice_number)
		body: dict[str, Any] = {
			"currency": (currency or "CAD").upper(),
			"transactionAmount": money(transaction_amount),
			"invoiceNumber": invoice,
		}
		customer = _customer_code(customer_code)
		if customer:
			body["customerCode"] = customer
		return self.request("POST", f"/devices/{code}/payment/purchase", json_body=body)

	def get_card_transaction(self, transaction_id: str) -> HelcimResponse:
		"""``GET /card-transactions/{id}``. This record is the source of truth after a webhook."""
		txn_id = _require_transaction_id(transaction_id)
		return self.request("GET", f"/card-transactions/{txn_id}")

	def list_card_transactions(
		self,
		*,
		invoice_number: str | None = None,
		card_batch_id: str | None = None,
		date_from: str | None = None,
		date_to: str | None = None,
	) -> HelcimResponse:
		"""``GET /card-transactions`` with the documented query parameters.

		``invoiceNumber`` is how the POS poll finds a hardware purchase, because
		the 202 response does not return an id.
		"""
		params: dict[str, Any] = {}
		if invoice_number:
			params["invoiceNumber"] = _require_invoice_number(invoice_number)
		if card_batch_id:
			params["cardBatchId"] = _require_transaction_id(str(card_batch_id))
		if date_from:
			params["dateFrom"] = date_from
		if date_to:
			params["dateTo"] = date_to
		return self.request("GET", "/card-transactions", params=params)

	def get_card_batch(self, card_batch_id: str) -> HelcimResponse:
		"""``GET /card-batches/{id}?collect-stats=true``. ``closed`` decides void versus refund."""
		batch_id = _require_transaction_id(str(card_batch_id))
		return self.request("GET", f"/card-batches/{batch_id}", params={"collect-stats": "true"})

	def list_card_batches(self) -> HelcimResponse:
		"""``GET /card-batches``. Used by the daily reconciliation sweep."""
		return self.request("GET", "/card-batches", params={"collect-stats": "true"})

	def refund(
		self,
		*,
		original_transaction_id: str,
		amount: Any,
		ip_address: str,
		idempotency_key: str,
	) -> HelcimResponse:
		"""``POST /payment/refund`` for a credit-card refund. The customer does not need to be present.

		In-person Interac debit (``cardType`` DB) cannot be refunded here.
		``idempotency-key`` is required. The same key and payload replays the
		original result for five minutes. The same key with a different payload
		returns 409.
		"""
		key = validate_idempotency_key(idempotency_key)
		body = {
			"originalTransactionId": int(_require_transaction_id(original_transaction_id)),
			"amount": money(amount),
			"ipAddress": _require_ip(ip_address),
		}
		return self.request("POST", "/payment/refund", json_body=body, idempotency_key=key)

	def start_debit_refund(
		self,
		device_code: str,
		*,
		transaction_amount: Any,
		original_transaction_id: str,
		invoice_number: str | None = None,
		currency: str | None = None,
	) -> HelcimResponse:
		"""``POST /devices/{code}/payment/refund`` for an Interac / debit card-present refund.

		Helcim requires the original card and a successful sale in a closed batch.
		The documented body is ``transactionAmount`` and ``originalTransactionId``.
		``invoiceNumber`` is also sent when we have one, so polling can find the
		result the same way as a purchase. 202 does not mean the refund finished.
		No idempotency key is sent: Helcim does not document one for this call.
		"""
		code = validate_device_code(device_code)
		body: dict[str, Any] = {
			"transactionAmount": money(transaction_amount),
			"originalTransactionId": int(_require_transaction_id(original_transaction_id)),
		}
		if invoice_number:
			body["invoiceNumber"] = _require_invoice_number(invoice_number)
		if currency:
			body["currency"] = currency.upper()
		return self.request("POST", f"/devices/{code}/payment/refund", json_body=body)

	def reverse(
		self,
		*,
		card_transaction_id: str,
		ip_address: str,
		idempotency_key: str,
	) -> HelcimResponse:
		"""``POST /payment/reverse`` voids the full amount while the batch is still open."""
		key = validate_idempotency_key(idempotency_key)
		body = {
			"cardTransactionId": int(_require_transaction_id(card_transaction_id)),
			"ipAddress": _require_ip(ip_address),
		}
		return self.request("POST", "/payment/reverse", json_body=body, idempotency_key=key)


def _parse_json(text: str) -> Any:
	raw = (text or "").strip()
	if not raw:
		return None
	try:
		return json.loads(raw)
	except json.JSONDecodeError:
		return None


def _require_invoice_number(invoice_number: str) -> str:
	value = (invoice_number or "").strip()
	if not INVOICE_NUMBER_RE.fullmatch(value):
		raise HelcimError("invoiceNumber must be 1-40 letters, numbers, hyphens, or underscores.")
	return value


def _require_transaction_id(transaction_id: str) -> str:
	value = str(transaction_id or "").strip()
	if not TRANSACTION_ID_RE.fullmatch(value):
		raise HelcimError("Helcim transaction ids must be numeric.")
	return value


def _require_ip(ip_address: str) -> str:
	value = (ip_address or "").strip()
	if not value or len(value) > 45 or any(ch.isspace() for ch in value):
		raise HelcimError("An IP address is required for Helcim refund and reverse.")
	return value


def _customer_code(customer_code: str | None) -> str:
	"""Helcim customer codes are short. Drop characters the API is unlikely to accept."""
	cleaned = re.sub(r"[^A-Za-z0-9_-]", "", customer_code or "")
	return cleaned[:20]


def _looks_secret(detail: str) -> bool:
	lowered = detail.lower()
	return any(marker in lowered for marker in _SECRET_MARKERS)
