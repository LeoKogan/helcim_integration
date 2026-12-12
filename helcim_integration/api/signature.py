"""Helcim webhook signature verification.

Helcim signs the raw body the same way Svix does. The signed content is
``{webhook-id}.{webhook-timestamp}.{raw body}``. The key is the webhook
verifier token, base64-decoded. A ``whsec_`` prefix is stripped first when
present, because that is the Svix form of the same secret.

The header looks like ``v1,<base64>`` and may contain more than one
space-separated signature. Any one match is enough.

Helcim retries for about ten hours (immediately, 5s, 5m, 30m, 2h, 5h, 10h).
Do not reject an old timestamp or those retries never land. Deduplicate on
``webhook-id`` instead. A timestamp more than five minutes in the future is
rejected so a clock-skewed or forged header is not stored.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import time

WEBHOOK_PATH = "/terminal-payments/webhook"
FUTURE_SKEW_SECONDS = 5 * 60


def normalize_webhook_path(path: str | None) -> str:
	cleaned = (path or "").strip()
	if not cleaned.startswith("/"):
		cleaned = "/" + cleaned
	if len(cleaned) > 1:
		cleaned = cleaned.rstrip("/")
	return cleaned


def is_webhook_path(path: str | None) -> bool:
	return normalize_webhook_path(path) == WEBHOOK_PATH


def path_contains_forbidden_word(path: str | None) -> bool:
	"""Helcim rejects webhook URLs that contain the word helcim, any case."""
	return "helcim" in (path or "").lower()


def decode_verifier_token(verifier_token: str) -> bytes | None:
	"""Return the HMAC key, or None when the token is empty or not base64."""
	token = (verifier_token or "").strip()
	if token.lower().startswith("whsec_"):
		token = token[6:]
	if not token:
		return None
	padded = token + "=" * (-len(token) % 4)
	try:
		key = base64.b64decode(padded, validate=False)
	except (binascii.Error, ValueError):
		return None
	if not key:
		return None
	return key


def sign_webhook(webhook_id: str, webhook_timestamp: str, raw_body: bytes, verifier_token: str) -> str:
	"""Build the ``v1`` signature Helcim places in ``webhook-signature``."""
	key = decode_verifier_token(verifier_token)
	if not key:
		raise ValueError("Webhook verifier token is missing or not valid base64.")
	signed = f"{webhook_id}.{webhook_timestamp}.{raw_body.decode('utf-8')}".encode()
	digest = hmac.new(key, signed, hashlib.sha256).digest()
	return base64.b64encode(digest).decode("ascii")


def verify_signature(
	raw_body: bytes,
	*,
	webhook_id: str,
	webhook_timestamp: str,
	webhook_signature: str,
	verifier_token: str,
	now: float | None = None,
) -> bool:
	"""Return True only when the header matches and the timestamp is not far in the future."""
	if not webhook_id or not webhook_timestamp or not webhook_signature or not verifier_token:
		return False
	if not _timestamp_acceptable(webhook_timestamp, now=now):
		return False
	try:
		expected = sign_webhook(webhook_id, webhook_timestamp, raw_body or b"", verifier_token)
	except (ValueError, binascii.Error):
		return False
	offered = _signature_values(webhook_signature)
	if not offered:
		return False
	return any(hmac.compare_digest(expected, candidate) for candidate in offered)


def webhook_replay_action(existing_outcome: str | None) -> str:
	"""Decide what a repeated ``webhook-id`` should do.

	``process`` — first time we have seen this id.
	``skip`` — it was already handled, or another worker is handling it.
	``reprocess`` — the previous attempt failed and Helcim is retrying.
	"""
	if not existing_outcome:
		return "process"
	if existing_outcome == "failed":
		return "reprocess"
	return "skip"


def _signature_values(header: str) -> list[str]:
	values = []
	for part in (header or "").split():
		if "," not in part:
			continue
		_version, signature = part.split(",", 1)
		signature = signature.strip()
		if signature:
			values.append(signature)
	return values


def _timestamp_acceptable(webhook_timestamp: str, *, now: float | None) -> bool:
	try:
		stamp = int(webhook_timestamp)
	except (TypeError, ValueError):
		return False
	current = time.time() if now is None else now
	# Reject only a future timestamp. Old timestamps are legitimate retries.
	return stamp <= current + FUTURE_SKEW_SECONDS
