"""Public webhook for Helcim terminal events.

URL: /terminal-payments/webhook

Helcim refuses deliver URLs that contain the word "helcim", so this route is
named for the terminal, not the processor. CSRF is not a substitute for the
HMAC check in ``helcim_integration.api.webhook``.
"""

from __future__ import annotations


def on_request():
	"""Return ``(status_code, payload)``. The page renderer writes the JSON response."""
	from helcim_integration.api.webhook import handle_webhook

	return handle_webhook()
