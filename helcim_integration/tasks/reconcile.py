"""Daily match of Helcim card transactions against Helcim Transaction.

Mismatches are flagged for a manager. This job does not refund, reverse, or
settle a batch. Helcim's default batch close (5 PM local) stays in Helcim.
"""

from __future__ import annotations

import frappe
from frappe.utils import add_days, nowdate

from helcim_integration.api.state import extract_transactions, reconcile_rows


def run_daily_reconciliation() -> None:
	if not frappe.db.exists("DocType", "Helcim Settings"):
		return
	settings = frappe.get_single("Helcim Settings")
	if not settings.enabled:
		return
	from helcim_integration.api.client import HelcimError
	from helcim_integration.api.pos import get_client

	date_from = add_days(nowdate(), -2)
	date_to = nowdate()
	try:
		response = get_client(settings).list_card_transactions(date_from=date_from, date_to=date_to)
	except HelcimError as exc:
		frappe.log_error(title="Helcim reconciliation failed", message=str(exc)[:500])
		return

	remote_rows = extract_transactions(response.data)
	local_rows = frappe.get_all(
		"Helcim Transaction",
		filters={"creation": [">=", f"{date_from} 00:00:00"]},
		fields=[
			"name",
			"status",
			"transaction_type",
			"amount",
			"transaction_id",
			"invoice_number",
			"invoice",
		],
		limit=1000,
	)
	issues = reconcile_rows(remote_rows, [dict(row) for row in local_rows])
	_apply_issues(local_rows, issues)
	orphans = [issue for issue in issues if issue["code"] == "Orphan On Helcim"]
	if orphans:
		frappe.log_error(
			title="Helcim reconciliation orphans",
			message="\n".join(
				f"{issue['transaction_id']} {issue['invoice_number']}: {issue['message']}" for issue in orphans
			)[:2000],
		)


def _apply_issues(local_rows, issues) -> None:
	by_id = {}
	for issue in issues:
		if issue["code"] == "Orphan On Helcim":
			continue
		by_id.setdefault(str(issue["transaction_id"]), issue)
	for row in local_rows:
		txn_id = str(row.get("transaction_id") or "")
		name = row.get("name")
		if not name or not txn_id:
			continue
		issue = by_id.get(txn_id)
		if issue:
			frappe.db.set_value(
				"Helcim Transaction",
				name,
				{"reconciliation_status": issue["code"], "reconciliation_note": issue["message"][:500]},
			)
		elif row.get("status") in {"Approved", "Refunded", "Reversed"}:
			frappe.db.set_value(
				"Helcim Transaction",
				name,
				{"reconciliation_status": "Matched", "reconciliation_note": ""},
			)
