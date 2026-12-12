"""List Helcim Transaction rows a manager should compare with the Helcim batch."""

import frappe


def execute(filters=None):
	filters = filters or {}
	columns = [
		{"label": "Transaction", "fieldname": "name", "fieldtype": "Link", "options": "Helcim Transaction", "width": 140},
		{"label": "Status", "fieldname": "status", "fieldtype": "Data", "width": 110},
		{"label": "Type", "fieldname": "transaction_type", "fieldtype": "Data", "width": 100},
		{"label": "Amount", "fieldname": "amount", "fieldtype": "Currency", "width": 110},
		{"label": "Invoice Number", "fieldname": "invoice_number", "fieldtype": "Data", "width": 160},
		{"label": "Helcim ID", "fieldname": "transaction_id", "fieldtype": "Data", "width": 120},
		{"label": "Card Type", "fieldname": "card_type", "fieldtype": "Data", "width": 90},
		{"label": "Reconciliation", "fieldname": "reconciliation_status", "fieldtype": "Data", "width": 160},
		{"label": "Note", "fieldname": "reconciliation_note", "fieldtype": "Data", "width": 280},
		{"label": "Invoice", "fieldname": "invoice", "fieldtype": "Dynamic Link", "options": "invoice_doctype", "width": 160},
	]
	query_filters = {}
	if filters.get("reconciliation_status"):
		query_filters["reconciliation_status"] = filters["reconciliation_status"]
	if filters.get("from_date"):
		query_filters["creation"] = [">=", f"{filters['from_date']} 00:00:00"]
	rows = frappe.get_all(
		"Helcim Transaction",
		filters=query_filters,
		fields=[column["fieldname"] for column in columns] + ["invoice_doctype", "orphan_approval"],
		order_by="modified desc",
		limit=500,
	)
	if not filters.get("reconciliation_status"):
		rows = [
			row
			for row in rows
			if row.get("reconciliation_status") not in (None, "", "Matched") or row.get("orphan_approval")
		]
	return columns, rows
