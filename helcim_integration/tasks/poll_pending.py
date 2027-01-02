"""Sweep Pending and Timed Out attempts.

The POS polls every two seconds while the cashier is waiting. This job covers
the cases where that browser is gone: a late approval after timeout, a missed
webhook, or a reader that finished after the cashier walked away, or an online
shopper who closed the page after paying. It does not start a new charge.
"""

from __future__ import annotations

import frappe
from frappe.utils import add_to_date, get_datetime, now_datetime, time_diff_in_seconds

TIMED_OUT_WATCH_HOURS = 24


def sweep_pending() -> None:
	if not frappe.db.exists("DocType", "Helcim Settings"):
		return
	settings = frappe.get_single("Helcim Settings")
	if settings.enabled:
		_sweep_register()
	if settings.enabled or settings.online_enabled:
		from helcim_integration.api.webhook import retry_receipts

		retry_receipts()
	# Also with the shop switched off: a shopper may have paid just before.
	from helcim_integration.api.online import sweep_checkouts

	sweep_checkouts()


def _sweep_register() -> None:
	from helcim_integration.api.pos import sync_transaction

	current = now_datetime()
	cutoff = add_to_date(current, hours=-TIMED_OUT_WATCH_HOURS)
	fields = ["name", "status", "creation", "last_polled_at"]
	# Query each status on its own, and leave Timed Out rows older than the
	# watch window out of the query. Otherwise old rows that are never due fill
	# the limit and newer attempts are never swept.
	rows = frappe.get_all(
		"Helcim Transaction",
		# Payment API refunds and voids (they have an idempotency key) cannot be
		# polled and wait for a manager. See pos._is_unconfirmed_api_return.
		filters={"status": "Pending", "idempotency_key": ["is", "not set"]},
		fields=fields,
		order_by="last_polled_at asc",
		limit=50,
	) + frappe.get_all(
		"Helcim Transaction",
		filters={"status": "Timed Out", "creation": [">=", str(cutoff)]},
		fields=fields,
		order_by="last_polled_at asc",
		limit=50,
	)
	for row in rows:
		if not _due(row, current):
			continue
		try:
			sync_transaction(row.name if hasattr(row, "name") else row.get("name"))
		except Exception as exc:  # noqa: BLE001 - one row must not stop the sweep
			frappe.db.rollback()
			frappe.log_error(title="Helcim pending sweep failed", message=str(exc)[:500])


def _due(row, current) -> bool:
	status = row.status if hasattr(row, "status") else row.get("status")
	created = row.creation if hasattr(row, "creation") else row.get("creation")
	polled = row.last_polled_at if hasattr(row, "last_polled_at") else row.get("last_polled_at")
	since_poll = 9999 if not polled else time_diff_in_seconds(current, get_datetime(polled))
	if status == "Pending":
		return since_poll >= 20
	if status == "Timed Out":
		age = time_diff_in_seconds(current, get_datetime(created))
		# Keep looking for a late approval for a day, then leave the row for a manager.
		return age <= TIMED_OUT_WATCH_HOURS * 3600 and since_poll >= 60
	return False
