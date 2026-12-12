"""Webhook HMAC and replay rules. No Frappe and no Helcim account."""

import base64
import hashlib
import hmac

from helcim_integration.api.signature import (
	WEBHOOK_PATH,
	is_webhook_path,
	path_contains_forbidden_word,
	sign_webhook,
	verify_signature,
	webhook_replay_action,
)

TOKEN = base64.b64encode(b"test-verifier-key-not-secret").decode("ascii")
BODY = b'{"id":"25764674","type":"cardTransaction"}'
WEBHOOK_ID = "msg_test_delivery_001"
TIMESTAMP = "1716412291"


def _independent_signature():
	signed = f"{WEBHOOK_ID}.{TIMESTAMP}.{BODY.decode()}".encode()
	digest = hmac.new(base64.b64decode(TOKEN), signed, hashlib.sha256).digest()
	return base64.b64encode(digest).decode()


def test_signature_matches_an_independent_hmac():
	header = f"v1,{_independent_signature()}"
	assert verify_signature(
		BODY,
		webhook_id=WEBHOOK_ID,
		webhook_timestamp=TIMESTAMP,
		webhook_signature=header,
		verifier_token=TOKEN,
		now=int(TIMESTAMP) + 10,
	)


def test_tampered_body_wrong_id_and_missing_header_are_rejected():
	good = f"v1,{sign_webhook(WEBHOOK_ID, TIMESTAMP, BODY, TOKEN)}"
	assert not verify_signature(
		BODY + b" ",
		webhook_id=WEBHOOK_ID,
		webhook_timestamp=TIMESTAMP,
		webhook_signature=good,
		verifier_token=TOKEN,
		now=int(TIMESTAMP) + 10,
	)
	assert not verify_signature(
		BODY,
		webhook_id="other-id",
		webhook_timestamp=TIMESTAMP,
		webhook_signature=good,
		verifier_token=TOKEN,
		now=int(TIMESTAMP) + 10,
	)
	assert not verify_signature(
		BODY,
		webhook_id=WEBHOOK_ID,
		webhook_timestamp=TIMESTAMP,
		webhook_signature="",
		verifier_token=TOKEN,
		now=int(TIMESTAMP) + 10,
	)


def test_old_retry_is_accepted_and_future_timestamp_is_not():
	header = f"v1,{sign_webhook(WEBHOOK_ID, TIMESTAMP, BODY, TOKEN)} v2,not-the-signature"
	assert verify_signature(
		BODY,
		webhook_id=WEBHOOK_ID,
		webhook_timestamp=TIMESTAMP,
		webhook_signature=header,
		verifier_token=TOKEN,
		now=int(TIMESTAMP) + 10 * 3600,
	)
	future = str(int(TIMESTAMP) + 3600)
	future_header = f"v1,{sign_webhook(WEBHOOK_ID, future, BODY, TOKEN)}"
	assert not verify_signature(
		BODY,
		webhook_id=WEBHOOK_ID,
		webhook_timestamp=future,
		webhook_signature=future_header,
		verifier_token=TOKEN,
		now=int(TIMESTAMP),
	)


def test_replay_dedup():
	assert webhook_replay_action(None) == "process"
	assert webhook_replay_action("") == "process"
	assert webhook_replay_action("processed") == "skip"
	assert webhook_replay_action("received") == "skip"
	assert webhook_replay_action("failed") == "reprocess"


def test_public_path_does_not_contain_helcim():
	assert WEBHOOK_PATH == "/terminal-payments/webhook"
	assert not path_contains_forbidden_word(WEBHOOK_PATH)
	assert is_webhook_path("/terminal-payments/webhook/")
	assert path_contains_forbidden_word("/api/method/helcim_integration.api.webhook.handle")
