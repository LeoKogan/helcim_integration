"""HelcimPay.js hash helpers. No network."""

import hashlib
import json

import pytest

from helcim_integration.api.helcim_pay import (
	compute_response_hash,
	parse_helcim_pay_response,
	redact_for_log,
	verify_helcim_pay_response,
)

SECRET = "sample-secret"
DATA = {
	"amount": "1.00",
	"approvalCode": "T355ST",
	"avsResponse": "X",
	"cardBatchId": "123456789",
	"cardHolderName": "Test Buyer",
	"cardType": "MC",
	"cardNumber": "5454545454",
	"cardToken": "abcdefghijkl1234567890",
	"currency": "CAD",
	"customerCode": "CST1234",
	"cvvResponse": "",
	"dateCreated": "2026-12-31 11:11:11",
	"invoiceNumber": "ACC-PRQ-2026-00001",
	"status": "APPROVED",
	"transactionId": "44158194",
	"type": "purchase",
	"warning": "",
}


def _hash(data=None, secret=SECRET):
	payload = json.dumps(data or DATA, separators=(",", ":"), ensure_ascii=True)
	return hashlib.sha256((payload + secret).encode()).hexdigest()


def test_hash_matches_helcim_python_recipe():
	assert compute_response_hash(DATA, SECRET) == _hash()


def test_valid_nested_success_payload():
	event = json.dumps({"status": 200, "data": {"data": DATA, "hash": _hash()}})
	assert verify_helcim_pay_response(event, SECRET)["transactionId"] == "44158194"


def test_invalid_hash_is_rejected():
	event = {"data": DATA, "hash": "0" * 64}
	with pytest.raises(ValueError, match="hash"):
		verify_helcim_pay_response(event, SECRET)


def test_parse_flat_hash_and_data():
	data, hash_value = parse_helcim_pay_response({"data": DATA, "hash": _hash()})
	assert data["amount"] == "1.00"
	assert hash_value == _hash()


def test_redact_for_log_strips_card_and_tokens():
	cleaned = redact_for_log(
		{"cardNumber": "5454545454", "secretToken": SECRET, "amount": "1.00", "nested": {"cardToken": "abc"}}
	)
	assert cleaned["cardNumber"] == "[redacted]"
	assert cleaned["secretToken"] == "[redacted]"
	assert cleaned["nested"]["cardToken"] == "[redacted]"
	assert cleaned["amount"] == "1.00"
	assert SECRET not in json.dumps(cleaned)
