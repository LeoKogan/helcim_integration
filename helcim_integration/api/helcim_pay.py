"""Frappe-free HelcimPay.js helpers: response parsing and hash checks.

Helcim hashes the JSON-encoded transaction ``data`` object plus the
``secretToken`` with SHA-256. The secret never leaves the server. Card
numbers and tokens are stripped before anything is logged.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

SECRET_KEYS = {
	"secretToken",
	"secret_token",
	"api_token",
	"api-token",
	"checkoutToken",
	"cardToken",
	"cardNumber",
	"cardHolderName",
	"bankAccountNumber",
	"bankToken",
}


def canonical_json(data: Any) -> str:
	"""JSON Helcim hashes: compact separators, unicode escaped."""
	if isinstance(data, str):
		data = json.loads(data)
	return json.dumps(data, separators=(",", ":"), ensure_ascii=True)


def compute_response_hash(transaction_data: Any, secret_token: str) -> str:
	"""SHA-256 of ``canonical JSON + secretToken``, matching Helcim's docs."""
	payload = canonical_json(transaction_data) + (secret_token or "")
	return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def hashes_match(expected: str, actual: str) -> bool:
	left = (expected or "").strip().lower()
	right = (actual or "").strip().lower()
	if not left or not right or len(left) != len(right):
		return False
	return hmac.compare_digest(left, right)


def parse_helcim_pay_response(event_message: Any) -> tuple[dict[str, Any], str]:
	"""Return ``(transaction_data, hash)`` from a HelcimPay.js SUCCESS payload.

	Accepts the raw ``eventMessage`` string or any of the nested shapes Helcim
	documents: ``{hash, data}``, ``{status, data: {hash, data}}``.
	"""
	payload = _as_dict(event_message)
	if "eventMessage" in payload and "hash" not in payload:
		return parse_helcim_pay_response(payload.get("eventMessage"))

	hash_value = str(payload.get("hash") or "")
	data = payload.get("data")

	if isinstance(data, str):
		data = _as_dict(data)

	if isinstance(data, dict) and "hash" in data and "data" in data:
		hash_value = str(data.get("hash") or hash_value)
		data = data.get("data")
		if isinstance(data, str):
			data = _as_dict(data)

	if not isinstance(data, dict):
		raise ValueError("HelcimPay.js response is missing transaction data.")
	if not hash_value:
		raise ValueError("HelcimPay.js response is missing the hash.")
	return data, hash_value


def verify_helcim_pay_response(event_message: Any, secret_token: str) -> dict[str, Any]:
	"""Parse the SUCCESS payload and reject it when the hash does not match."""
	if not secret_token:
		raise ValueError("HelcimPay.js secret is missing.")
	data, hash_value = parse_helcim_pay_response(event_message)
	computed = compute_response_hash(data, secret_token)
	if not hashes_match(computed, hash_value):
		raise ValueError("HelcimPay.js response hash did not match.")
	return data


def redact_for_log(value: Any) -> Any:
	"""Drop card data and tokens from a structure that might be logged."""
	if isinstance(value, dict):
		cleaned = {}
		for key, item in value.items():
			if key in SECRET_KEYS or "token" in str(key).lower() or "secret" in str(key).lower():
				cleaned[key] = "[redacted]"
			else:
				cleaned[key] = redact_for_log(item)
		return cleaned
	if isinstance(value, list):
		return [redact_for_log(item) for item in value]
	return value


def _as_dict(value: Any) -> dict[str, Any]:
	if isinstance(value, dict):
		return value
	if isinstance(value, str):
		text = value.strip()
		if not text:
			raise ValueError("HelcimPay.js response is empty.")
		parsed = json.loads(text)
		if not isinstance(parsed, dict):
			raise ValueError("HelcimPay.js response is not an object.")
		return parsed
	raise ValueError("HelcimPay.js response is not an object.")
