frappe.ui.form.on("Helcim Settings", {
	refresh(frm) {
		const url = window.location.origin + "/terminal-payments/webhook";
		frm.set_intro(
			__(
				"In Helcim, set the webhook deliver URL to {0}. It must be HTTPS and must not contain the word Helcim. Subscribe to cardTransaction and terminalCancel.",
				[url]
			)
		);
	},
});
