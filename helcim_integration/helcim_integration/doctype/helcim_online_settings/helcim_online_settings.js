frappe.ui.form.on("Helcim Online Settings", {
	refresh(frm) {
		const origin = window.location.origin;
		frm.set_intro(
			__(
				"In Helcim, create an API Access Configuration for HelcimPay.js. Check the checkout integration box and add {0} as an allowed URL. Paste the token below. Card data never touches this site.",
				[origin + "/helcim_checkout"]
			)
		);
	},
});
