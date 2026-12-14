// Loaded on the standard ERPNext v16 Point of Sale page via hooks.page_js.
// Payment.after_render() fires POS Invoice / after_payment_render. This file
// adds the Helcim charge bar there. It does not patch Vue POS or POS Awesome.
//
// The browser never sees the Helcim token. It only calls whitelisted methods.
// Polling every 2 seconds is required on a store LAN, where Helcim cannot reach
// the webhook. Realtime is an extra path for when the webhook is public.

// ERPNext v16 POS can create POS Invoices or Sales Invoices (POS Settings >
// Invoice Type). The payment screen fires after_payment_render on either.
["POS Invoice", "Sales Invoice"].forEach((doctype) => {
	frappe.ui.form.on(doctype, {
		after_payment_render(frm) {
			helcim_pos.setup(frm);
		},
	});
});

const helcim_pos = {
	setup(frm) {
		this.frm = frm;
		this.ensure_realtime();
		frappe.call({
			method: "helcim_integration.api.pos.get_pos_context",
			args: { pos_invoice: frm.doc.name, invoice_doctype: frm.doc.doctype },
		}).then((response) => {
			if (!this.frm || this.frm.doc.name !== frm.doc.name) {
				return;
			}
			this.context = response.message || { enabled: false };
			this.render_bar();
		});
	},

	ensure_realtime() {
		if (this._listening) {
			return;
		}
		this._listening = true;
		frappe.realtime.on("helcim_payment_update", (data) => {
			if (!this.frm || !data || data.invoice !== this.frm.doc.name) {
				return;
			}
			this.on_update(data);
		});
	},

	render_bar() {
		const $pane = $(".payment-container:visible").last();
		$pane.find("#helcim-charge-bar").remove();
		if (!this.context || !this.context.enabled || !this.context.mode_of_payment) {
			return;
		}
		if (!$pane.length) {
			return;
		}
		this.lock_mode_input();
		const mode = this.context.mode_of_payment;
		const amount = this.default_amount(mode);
		const terminals = this.context.terminals || [];
		const saved = localStorage.getItem(this.storage_key()) || "";
		const options = terminals
			.map((terminal) => {
				const selected = terminal.name === saved || terminal.device_code === saved ? " selected" : "";
				const label = frappe.utils.escape_html(terminal.nickname || terminal.device_code);
				return `<option value="${frappe.utils.escape_html(terminal.name)}"${selected}>${label}</option>`;
			})
			.join("");
		const bar = $(`
			<div id="helcim-charge-bar" style="margin:12px 16px;padding:12px;border:1px solid var(--border-color);border-radius:8px;background:var(--fg-color);">
				<div style="font-weight:600;margin-bottom:8px;">${__("Charge on Helcim")}</div>
				<div style="display:flex;gap:8px;flex-wrap:wrap;align-items:end;">
					<label style="display:flex;flex-direction:column;font-size:12px;">
						${__("Amount")}
						<input type="number" class="form-control input-sm helcim-amount" min="0.01" step="0.01" value="${amount}" style="width:120px;">
					</label>
					<label style="display:flex;flex-direction:column;font-size:12px;">
						${__("Reader")}
						<select class="form-control input-sm helcim-terminal" style="width:180px;">${options}</select>
					</label>
					<button type="button" class="btn btn-primary btn-sm helcim-charge">${__("Charge on Helcim")}</button>
					<button type="button" class="btn btn-default btn-sm helcim-recheck">${__("Recheck")}</button>
					<button type="button" class="btn btn-default btn-sm helcim-ping">${__("Ping reader")}</button>
					<button type="button" class="btn btn-default btn-sm helcim-stop" style="display:none;">${__("Stop waiting")}</button>
				</div>
				<div class="helcim-status text-muted" style="margin-top:8px;font-size:12px;"></div>
			</div>
		`);
		$pane.find(".totals-section").before(bar);
		bar.find(".helcim-terminal").on("change", () => {
			localStorage.setItem(this.storage_key(), bar.find(".helcim-terminal").val() || "");
		});
		bar.find(".helcim-charge").on("click", () => this.charge());
		bar.find(".helcim-recheck").on("click", () => this.recheck());
		bar.find(".helcim-ping").on("click", () => this.ping());
		bar.find(".helcim-stop").on("click", () => this.stop_waiting());
		this.$bar = bar;
		const latest = this.context.latest;
		if (latest && latest.status === "Pending") {
			this.wait_for(latest.name);
		} else if (latest && latest.status === "Timed Out" && !latest.rechecked) {
			this.set_status(__("The last charge timed out. Recheck it before charging again."));
		}
	},

	storage_key() {
		const profile = (this.frm && this.frm.doc.pos_profile) || "default";
		return `helcim_terminal::${profile}`;
	},

	default_amount(mode) {
		// Split tender: cash stays on the cash line. Charge the Helcim line if
		// the cashier entered one, otherwise the unpaid remainder.
		const payments = (this.frm.doc.payments || []).filter((row) => row.mode_of_payment === mode);
		const typed = payments.reduce((sum, row) => sum + flt(row.amount), 0);
		if (typed > 0) {
			return flt(typed, 2);
		}
		const others = (this.frm.doc.payments || [])
			.filter((row) => row.mode_of_payment !== mode)
			.reduce((sum, row) => sum + flt(row.amount), 0);
		const total = flt(this.frm.doc.rounded_total) || flt(this.frm.doc.grand_total);
		return flt(Math.max(total - others, 0), 2);
	},

	lock_mode_input() {
		// The Helcim amount is filled in by the server after approval. Typing a
		// number and hitting Complete Order is blocked again in before_submit.
		const slug = this.sanitize(this.context.mode_of_payment);
		const $input = $(".payment-container:visible").find(`.${slug}.mode-of-payment-control input`);
		$input.prop("readonly", true);
	},

	sanitize(mode) {
		return (mode || "")
			.replace(/ +/g, "_")
			.replace(/[^\p{L}\p{N}_-]/gu, "")
			.replace(/^[^_a-zA-Z\p{L}]+/u, "")
			.toLowerCase();
	},

	selected_terminal() {
		return (this.$bar && this.$bar.find(".helcim-terminal").val()) || "";
	},

	charge() {
		const amount = flt(this.$bar.find(".helcim-amount").val(), 2);
		if (amount <= 0) {
			frappe.msgprint(__("Enter an amount to charge on Helcim."));
			return;
		}
		frappe.call({
			method: "helcim_integration.api.pos.start_purchase",
			args: {
				pos_invoice: this.frm.doc.name,
				invoice_doctype: this.frm.doc.doctype,
				amount,
				terminal: this.selected_terminal(),
			},
			freeze: true,
			freeze_message: __("Sending the amount to the Helcim reader..."),
		}).then((response) => {
			const message = response.message || {};
			if (message.uncertain) {
				this.set_status(message.message || __("The reader may have the charge. Rechecking. Do not send it again."));
			} else {
				this.set_status(__("Waiting for the customer on the reader."));
			}
			if (message.transaction) {
				this.wait_for(message.transaction);
			}
		});
	},

	wait_for(transaction) {
		this.transaction = transaction;
		if (this.$bar) {
			this.$bar.find(".helcim-stop").show();
		}
		if (this._timer) {
			clearInterval(this._timer);
		}
		// Two seconds is the fallback when webhooks cannot reach this site.
		this._timer = setInterval(() => {
			frappe.call({
				method: "helcim_integration.api.pos.get_status",
				args: { transaction },
			}).then((response) => {
				const message = response.message || {};
				if (message.status && message.status !== "Pending") {
					this.on_update(message);
				}
			});
		}, 2000);
	},

	stop_waiting() {
		// This only stops the POS spinner. The reader can still approve, and the
		// minute sweep will pick that up. It does not send a second purchase.
		if (this._timer) {
			clearInterval(this._timer);
			this._timer = null;
		}
		if (this.$bar) {
			this.$bar.find(".helcim-stop").hide();
		}
		this.set_status(
			__("Stopped waiting here. The reader may still finish. Recheck before charging again.")
		);
	},

	recheck() {
		const latest = (this.context && this.context.latest) || {};
		const name = this.transaction || latest.name;
		if (!name) {
			frappe.msgprint(__("There is no Helcim attempt to recheck."));
			return;
		}
		frappe.call({
			method: "helcim_integration.api.pos.recheck_transaction",
			args: { transaction: name },
			freeze: true,
			freeze_message: __("Asking Helcim for the result..."),
		}).then((response) => this.on_update(response.message || {}));
	},

	ping() {
		const terminal = this.selected_terminal();
		if (!terminal) {
			frappe.msgprint(__("Choose a Helcim reader first."));
			return;
		}
		frappe.call({
			method: "helcim_integration.api.pos.ping_terminal",
			args: { terminal },
			freeze: true,
			freeze_message: __("Pinging the reader..."),
		}).then((response) => {
			const message = response.message || {};
			this.set_status(
				message.ok
					? __("Ping sent to {0}.", [message.nickname || message.device_code])
					: __("The reader did not accept the ping.")
			);
		});
	},

	on_update(data) {
		if (!data || (data.invoice && this.frm && data.invoice !== this.frm.doc.name && data.pos_invoice !== this.frm.doc.name)) {
			return;
		}
		if (data.status === "Pending") {
			return;
		}
		if (this._timer) {
			clearInterval(this._timer);
			this._timer = null;
		}
		if (this.$bar) {
			this.$bar.find(".helcim-stop").hide();
		}
		if (data.status === "Approved") {
			const text = data.late_approval
				? __("The card was approved after the wait. The payment was applied. Do not charge this tender again.")
				: __("Card payment approved.");
			frappe.show_alert({ message: data.orphan_approval ? data.message || text : text, indicator: data.orphan_approval ? "orange" : "green" });
			if (!data.orphan_approval && this.frm) {
				this.frm.reload_doc();
			}
			return;
		}
		if (data.status === "Refunded" || data.status === "Reversed") {
			frappe.show_alert({ message: data.message || data.status, indicator: "green" });
			if (this.frm) {
				this.frm.reload_doc();
			}
			return;
		}
		frappe.show_alert({
			message: data.message || __("Card payment {0}", [data.status]),
			indicator: data.status === "Timed Out" ? "orange" : "red",
		});
		this.set_status(data.message || data.status);
	},

	set_status(text) {
		if (this.$bar) {
			this.$bar.find(".helcim-status").text(text || "");
		}
	},
};
