app_name = "helcim_integration"
app_title = "Helcim Integration"
app_publisher = "Nardo"
app_description = "Helcim card-present terminals for ERPNext POS and HelcimPay.js online checkout"
app_license = "mit"
app_logo_url = "/assets/helcim_integration/images/helcim_integration.svg"

# Standard ERPNext only. Do not add retail, Outlets, or other custom apps.
required_apps = ["frappe", "erpnext", "payments"]

add_to_apps_screen = [
	{
		"name": "helcim_integration",
		"logo": "/assets/helcim_integration/images/helcim_integration.svg",
		"title": "Helcim Integration",
		"route": "/app/helcim",
	}
]

# Standard Desk Point of Sale page (not the Vue POS Awesome page).
page_js = {"point-of-sale": "public/js/pos_helcim.js"}

# Runs before the generic website renderer. The public path has no "helcim" in it.
page_renderer = ["helcim_integration.www_router.TerminalPaymentsWebhook"]

# Too late to change CSRF for the current request. The wrapper installed from
# the package import covers later requests on this worker. See csrf.py.
before_request = ["helcim_integration.csrf.prepare_request"]

doc_events = {
	# Every register offers Helcim. See pos_profiles.py.
	"POS Profile": {
		"before_validate": "helcim_integration.pos_profiles.add_to_new_profile",
	},
	"POS Invoice": {
		"before_submit": "helcim_integration.events.before_submit",
		"before_cancel": "helcim_integration.events.before_cancel",
	},
	"Sales Invoice": {
		"before_submit": "helcim_integration.events.before_submit",
		"before_cancel": "helcim_integration.events.before_cancel",
	},
}

scheduler_events = {
	"cron": {
		# Late approvals and abandoned reader prompts. The open POS also polls every 2 seconds.
		"*/1 * * * *": [
			"helcim_integration.tasks.poll_pending.sweep_pending",
		]
	},
	"daily": [
		"helcim_integration.tasks.reconcile.run_daily_reconciliation",
	],
}

fixtures = [
	{"dt": "Custom Field", "filters": [["module", "=", "Helcim Integration"]]},
]

after_install = "helcim_integration.install.after_install"
after_migrate = "helcim_integration.install.after_migrate"


# Help menu links
help_menu = [
	{"label": "Report Bug", "url": "https://github.com/LeoKogan/helcim_integration/issues/new?template=bug_report.yml", "target": "_blank"},
	{"label": "Request Feature", "url": "https://github.com/LeoKogan/helcim_integration/issues/new?template=feature_request.yml", "target": "_blank"},
	{"label": "Support on Ko-fi", "url": "https://ko-fi.com/leonardokogan", "target": "_blank"},
]
