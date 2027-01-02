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
	if not settings.enabled and not settings.online_enabled:
		return
	from helcim_integration.api.client import HelcimError

	if settings.enabled:
		from helcim_integration.api.pos import get_client
	else:
		from helcim_integration.api.online import get_client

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
			"reconciliation_status",
		],
		limit=1000,
	)
	# Online payments are kept on Helcim Online Checkout, not as a Helcim Transaction.
	online_ids = {
		str(txn_id)
		for txn_id in frappe.get_all(
			"Helcim Online Checkout",
			filters={"status": "Completed", "transaction_id": ["is", "set"], "modified": [">=", f"{date_from} 00:00:00"]},
			pluck="transaction_id",
			limit=0,
		)
	}
	remote_rows = [row for row in remote_rows if str(row.get("transactionId") or "") not in online_ids]
	issues = reconcile_rows(remote_rows, [dict(row) for row in local_rows])
	issues = _confirm_missing(get_client(settings), issues)
	_apply_issues(local_rows, issues)
	orphans = [issue for issue in issues if issue["code"] == "Orphan On Helcim"]
	if orphans:
		frappe.log_error(
			title="Helcim reconciliation orphans",
			message="\n".join(
				f"{issue['transaction_id']} {issue['invoice_number']}: {issue['message']}" for issue in orphans
			)[:2000],
		)


MAX_MISSING_LOOKUPS = 100

# Flags a manager has to clear by hand. The daily job must not reset them to Matched.
_STICKY_STATUSES = {"Orphan On Helcim", "Needs Review", "Amount Mismatch", "Refund Missing"}


def _confirm_missing(client, issues: list[dict]) -> list[dict]:
	"""Look each "Missing On Helcim" row up by id before flagging it.

	The list endpoint returns one page, so a busy day can leave real
	transactions out of it. A row Helcim returns by id is not missing.
	"""
	from helcim_integration.api.client import HelcimError

	kept = []
	lookups = 0
	for issue in issues:
		if issue["code"] != "Missing On Helcim":
			kept.append(issue)
			continue
		if lookups >= MAX_MISSING_LOOKUPS:
			continue  # unconfirmed: do not flag it today
		lookups += 1
		try:
			found = extract_transactions(client.get_card_transaction(str(issue["transaction_id"])).data)
		except HelcimError as exc:
			if getattr(exc, "status_code", None) == 404:
				kept.append(issue)
			continue
		if not found:
			kept.append(issue)
	return kept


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
		elif row.get("status") in {"Approved", "Refunded", "Reversed"} and row.get(
			"reconciliation_status"
		) not in _STICKY_STATUSES:
			frappe.db.set_value(
				"Helcim Transaction",
				name,
				{"reconciliation_status": "Matched", "reconciliation_note": ""},
			)
