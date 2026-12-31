"""Checkout page context. Tokens are fetched by the browser after load."""

from __future__ import annotations

import frappe

no_cache = 1


def get_context(context):
	context.no_cache = 1
	context.payment_request = (
		frappe.form_dict.get("payment_request")
		or frappe.form_dict.get("reference_docname")
		or frappe.form_dict.get("order_id")
		or ""
	)
	return context
