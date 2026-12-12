frappe.query_reports["Helcim Reconciliation"] = {
	filters: [
		{
			fieldname: "from_date",
			label: __("From Date"),
			fieldtype: "Date",
			default: frappe.datetime.add_days(frappe.datetime.get_today(), -1),
		},
		{
			fieldname: "reconciliation_status",
			label: __("Reconciliation Status"),
			fieldtype: "Select",
			options: "\nMatched\nOrphan On Helcim\nMissing On Helcim\nAmount Mismatch\nRefund Missing\nNeeds Review",
		},
	],
};
