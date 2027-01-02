frappe.ui.form.on("Helcim Settings", {
	refresh(frm) {
		const origin = window.location.origin;
		frm.set_intro(
			[
				__(
					"One API token covers the card readers and the online shop. In Helcim's API Access Configuration, tick the checkout integration box and add {0}.",
					[origin + "/helcim_checkout"]
				),
				__(
					"Then set the webhook deliver URL to {0} and subscribe to cardTransaction and terminalCancel. Both addresses must be HTTPS.",
					[origin + "/terminal-payments/webhook"]
				),
			].join(" ")
		);
	},
});
