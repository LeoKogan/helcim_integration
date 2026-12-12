"""Website renderer for ``/terminal-payments/webhook``.

The folder name contains a hyphen, so Python cannot import it as a package.
The handler module is loaded from its path. Frappe still routes the URL
because this renderer is registered in ``hooks.page_renderer`` and runs before
the generic website pages.
"""

from __future__ import annotations

import importlib.util
import json
import os

from helcim_integration.api.signature import is_webhook_path

_MODULE = None


def _webhook_module():
	global _MODULE
	if _MODULE is not None:
		return _MODULE
	path = os.path.join(os.path.dirname(__file__), "www", "terminal-payments", "webhook.py")
	spec = importlib.util.spec_from_file_location("helcim_terminal_payments_webhook", path)
	if spec is None or spec.loader is None:
		raise ImportError(f"Cannot load terminal webhook handler at {path}")
	module = importlib.util.module_from_spec(spec)
	spec.loader.exec_module(module)
	_MODULE = module
	return module


class TerminalPaymentsWebhook:
	"""Public POST endpoint Helcim calls. The path must not contain 'helcim'."""

	def __init__(self, path, http_status_code=None):
		self.path = path
		self.http_status_code = http_status_code

	def can_render(self) -> bool:
		return is_webhook_path("/" + str(self.path or "").strip("/"))

	def render(self):
		from werkzeug.wrappers import Response

		status, payload = _webhook_module().on_request()
		return Response(
			json.dumps(payload),
			status=status,
			mimetype="application/json",
		)
