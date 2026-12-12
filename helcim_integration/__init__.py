"""Helcim card-present payments for ERPNext POS.

Importing this package must stay safe in unit tests that do not have Frappe
installed. The CSRF exemption is installed only when Frappe is importable.
"""

__version__ = "0.1.0"


def _install_csrf_exemption():
	"""Skip Frappe's CSRF check for the public terminal webhook.

	Frappe v16 runs ``HTTPRequest.validate_csrf_token`` before ``before_request``
	hooks. A cookie-less Guest call has no CSRF token and is already allowed.
	Once this package has been imported in a worker (Desk, scheduler, or a
	previous request), the wrapper also lets Helcim's POST through if a stray
	session cookie is present. The webhook still requires a valid HMAC.
	"""
	try:
		from helcim_integration.csrf import install_webhook_csrf_exemption
	except Exception:  # noqa: BLE001 - import must succeed without Frappe
		return
	try:
		install_webhook_csrf_exemption()
	except Exception:  # noqa: BLE001 - import must succeed without Frappe
		return


_install_csrf_exemption()
