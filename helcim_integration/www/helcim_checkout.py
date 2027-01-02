"""Checkout page context. Tokens are fetched by the browser after load."""

from __future__ import annotations

import frappe

from helcim_integration.api.online import checkout_availability

no_cache = 1


def get_context(context):
	context.no_cache = 1
	context.payment_request = (
		frappe.form_dict.get("payment_request")
		or frappe.form_dict.get("reference_docname")
		or frappe.form_dict.get("order_id")
		or ""
	)
	availability = checkout_availability(context.payment_request)
	context.can_pay = availability["can_pay"]
	context.reason = availability["reason"]
	context.message = availability["message"]
	context.return_url = availability["return_url"]
	context.return_label = availability["return_label"]
	context.unavailable_message = availability["unavailable_message"]
	context.insecure_message = availability["insecure_message"]
	return context
