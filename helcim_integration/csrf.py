"""Exempt the public terminal webhook from Frappe's CSRF check.

``before_request`` runs too late to change the current request: Frappe v16
validates the CSRF token inside ``HTTPRequest`` before those hooks. Installing
this wrapper on the class covers later requests in the same worker, including
a Helcim retry that happens to carry a cookie.

Guest calls with no session cookie have no CSRF token. Frappe already skips
the check in that case, which is how a normal Helcim delivery is accepted.
The HMAC check in the webhook handler is what proves the caller.
"""

from __future__ import annotations

from helcim_integration.api.signature import is_webhook_path

_INSTALLED = False


def install_webhook_csrf_exemption() -> None:
	"""Wrap ``HTTPRequest.validate_csrf_token`` once per process."""
	global _INSTALLED
	if _INSTALLED:
		return

	import frappe
	from frappe.auth import HTTPRequest

	if getattr(HTTPRequest.validate_csrf_token, "_helcim_terminal_webhook", False):
		_INSTALLED = True
		return

	original = HTTPRequest.validate_csrf_token

	def validate_csrf_token(self):
		request = getattr(frappe, "request", None)
		path = getattr(request, "path", "") if request is not None else ""
		if is_webhook_path(path):
			return
		return original(self)

	validate_csrf_token._helcim_terminal_webhook = True  # type: ignore[attr-defined]
	HTTPRequest.validate_csrf_token = validate_csrf_token
	_INSTALLED = True


def prepare_request() -> None:
	"""``before_request`` hook. Re-installs the exemption if this worker just imported the app."""
	try:
		install_webhook_csrf_exemption()
	except Exception:  # noqa: BLE001 - a missing auth class must not break the request
		return
