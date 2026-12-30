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
		paid_amount(frm) {
			helcim_pos.on_paid_amount(frm);
		},
	});
});

const HELCIM_STYLE = `
	.payment-container-left.has-helcim { display: flex; flex-direction: column; height: calc(100vh - 320px); min-height: 18rem; }
	.payment-container-left.has-helcim .payment-modes { flex: 1; height: auto; min-height: 0; overflow-y: auto; }
	#helcim-charge-bar { flex: none; margin: 8px 12px 0 4px; padding: 12px; border: 1px solid var(--border-color); border-radius: 8px; background: var(--fg-color); }
	#helcim-charge-bar .helcim-title { font-weight: 600; margin-bottom: 8px; }
	#helcim-charge-bar .helcim-row { display: flex; gap: 8px; margin-bottom: 8px; }
	#helcim-charge-bar .helcim-row label { flex: 1; min-width: 0; margin: 0; font-size: 12px; }
	#helcim-charge-bar .helcim-main { width: 100%; }
	#helcim-charge-bar .helcim-links { display: flex; gap: 12px; margin-top: 8px; font-size: 12px; }
	#helcim-charge-bar .helcim-status { margin-top: 8px; font-size: 13px; }
	#helcim-charge-bar .helcim-status:empty { display: none; }
	.point-of-sale-app.helcim-waiting .customer-cart-container,
	.point-of-sale-app.helcim-waiting .payment-modes,
	.point-of-sale-app.helcim-waiting .payment-container-right,
	.point-of-sale-app.helcim-waiting .submit-order-btn { pointer-events: none; opacity: 0.6; }
`;

const helcim_pos = {
	setup(frm) {
		this.stop_polling();
		this.frm = frm;
		this.context = null;
		this.transaction = null;
		this.edited = false;
		$("#helcim-charge-bar").remove();
		this.ensure_realtime();
		return frappe
			.call({
				method: "helcim_integration.api.pos.get_pos_context",
				args: { pos_invoice: frm.doc.name, invoice_doctype: frm.doc.doctype },
			})
			.then((response) => {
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

	latest() {
		return (this.context && this.context.latest) || {};
	},

	is_done(status) {
		return ["Approved", "Refunded", "Reversed"].includes(status);
	},

	// A sale whose card was charged, or a return whose card was refunded.
	is_settled() {
		return this.is_done(this.latest().status);
	},

	money(amount) {
		return format_currency(Math.abs(flt(amount)), this.frm.doc.currency);
	},

	render_bar() {
		const $left = $(".payment-container:visible").last().find(".payment-container-left");
		$("#helcim-charge-bar").remove();
		$left.removeClass("has-helcim");
		if ($left.length && this.not_set_up()) {
			this.intercept_mode_tile($left);
			this.clear_unpaid_amount();
			return;
		}
		if (!$left.length || !this.context || !this.context.enabled || !this.context.mode_of_payment) {
			return;
		}
		if (this.frm.doc.is_return && !this.context.refund && !this.is_settled()) {
			// Nothing on the original sale was paid through Helcim.
			return;
		}
		if (!document.getElementById("helcim-pos-style")) {
			$(`<style id="helcim-pos-style"></style>`).text(HELCIM_STYLE).appendTo("head");
		}
		this.$bar = $(`
			<div id="helcim-charge-bar">
				<div class="helcim-title"></div>
				<div class="helcim-form">
					<div class="helcim-row">
						<label>${__("Amount")}
							<input type="number" class="form-control input-sm helcim-amount" min="0.01" step="0.01">
						</label>
						<label class="helcim-reader">${__("Reader")}
							<select class="form-control input-sm helcim-terminal"></select>
						</label>
					</div>
					<button type="button" class="btn btn-primary btn-sm helcim-main helcim-charge"></button>
				</div>
				<div class="helcim-status"></div>
				<div class="helcim-links">
					<a class="helcim-recheck">${__("Recheck")}</a>
					<a class="helcim-ping">${__("Ping reader")}</a>
					<a class="helcim-stop">${__("Stop waiting")}</a>
				</div>
			</div>
		`);
		$left.addClass("has-helcim").append(this.$bar);
		this.fill_terminals();
		this.intercept_mode_tile($left);

		const is_return = this.frm.doc.is_return;
		this.$bar.find(".helcim-title").text(is_return ? __("Refund on Helcim") : __("Charge on Helcim"));
		this.$bar.find(".helcim-charge").text(is_return ? __("Refund to card") : __("Charge on Helcim"));
		this.$bar.find(".helcim-amount").on("input", () => (this.edited = true));
		this.$bar.find(".helcim-charge").on("click", () => (is_return ? this.refund() : this.charge()));
		this.$bar.find(".helcim-recheck").on("click", () => this.recheck());
		this.$bar.find(".helcim-ping").on("click", () => this.ping());
		this.$bar.find(".helcim-stop").on("click", () => this.stop_waiting());
		this.show_state();
	},

	/** The Helcim line is on the register, but Helcim can't take a card yet. */
	not_set_up() {
		return !!(this.context && !this.context.enabled && this.context.mode_of_payment);
	},

	fill_terminals() {
		const $select = this.$bar.find(".helcim-terminal");
		const terminals = this.context.terminals || [];
		const saved = localStorage.getItem(this.storage_key()) || "";
		const chosen =
			terminals.find((row) => row.name === saved) ||
			terminals.find((row) => row.is_default) ||
			terminals[0];
		terminals.forEach((row) => {
			$("<option>")
				.val(row.name)
				.text(row.nickname || row.device_code)
				.prop("selected", row === chosen)
				.appendTo($select);
		});
		this.$bar.find(".helcim-reader").toggle(terminals.length > 1);
		$select.on("change", () => localStorage.setItem(this.storage_key(), $select.val() || ""));
	},

	/** Set the panel up for the last attempt on this invoice. */
	show_state() {
		const latest = this.latest();
		const is_return = this.frm.doc.is_return;
		const settled = this.is_settled();
		const waiting = latest.status === "Pending";
		this.$bar.find(".helcim-form").toggle(!settled);
		this.$bar.find(".helcim-links").toggle(!settled);
		this.$bar.find(".helcim-recheck").toggle(!settled && !!latest.name);
		this.$bar.find(".helcim-ping").toggle(!is_return || !!(this.context.refund || {}).on_reader);
		this.refresh_amount();
		this.set_waiting(waiting);

		if (settled) {
			const card = latest.card_type ? ` (${latest.card_type})` : "";
			const text = is_return
				? __("{0} refunded to the card{1}.", [this.money(latest.amount), card])
				: __("{0} approved on the card{1}.", [this.money(latest.amount), card]);
			const due = is_return ? 0 : this.amount_due();
			this.set_status(
				latest.orphan_approval
					? latest.error_message || text
					: due > 0
					? `${text} ${__("{0} is still to pay another way.", [this.money(due)])}`
					: `${text} ${__("Press Complete Order.")}`,
				latest.orphan_approval ? "orange" : "green"
			);
			return;
		}
		if (waiting) {
			this.set_status(__("Waiting for the customer on the reader."));
			this.wait_for(latest.name);
		} else if (is_return && !this.context.refund.allowed) {
			this.$bar.find(".helcim-form").hide();
			this.set_status(__("This sale was paid by card. Ask a manager to sign in and refund the card."));
		} else if (latest.status === "Timed Out" && !latest.rechecked) {
			this.set_status(__("The last charge got no answer. Press Recheck before you charge again."), "orange");
		} else if (["Declined", "Cancelled", "Timed Out"].includes(latest.status)) {
			this.set_status(this.failure_text(latest), "red");
		} else if (!is_return && !(this.context.terminals || []).length) {
			this.$bar.find(".helcim-charge").prop("disabled", true);
			this.set_status(__("No active Helcim reader is set up for this POS Profile."), "orange");
		}
		if (!is_return && !waiting) {
			this.clear_unpaid_amount();
		}
	},

	failure_text(data) {
		if (this.frm.doc.is_return) {
			return __("The refund did not go through ({0}). You can try again.", [__(data.status)]);
		}
		if (data.status === "Declined") {
			return __("Declined. Nothing was charged. Try again, another card, or another payment method.");
		}
		if (data.status === "Timed Out") {
			return __("Helcim has no payment for this charge. You can charge again.");
		}
		return data.message || data.error_message || __("Cancelled. Nothing was charged.");
	},

	storage_key() {
		const profile = (this.frm && this.frm.doc.pos_profile) || "default";
		return `helcim_terminal::${profile}`;
	},

	mode_row() {
		return (this.frm.doc.payments || []).find(
			(row) => row.mode_of_payment === this.context.mode_of_payment
		);
	},

	invoice_total() {
		const doc = this.frm.doc;
		return cint(frappe.sys_defaults.disable_rounded_total)
			? flt(doc.grand_total)
			: flt(doc.rounded_total) || flt(doc.grand_total);
	},

	/** What is left after every other tender. paid_amount includes loyalty points. */
	amount_due() {
		return flt(this.invoice_total() - flt(this.frm.doc.paid_amount), 2);
	},

	default_amount() {
		const own = flt((this.mode_row() || {}).amount);
		if (this.frm.doc.is_return) {
			const most = Math.min(flt((this.context.refund || {}).amount), Math.abs(this.invoice_total()));
			return flt(own < 0 ? Math.min(Math.abs(own), most) : most, 2);
		}
		return flt(Math.max(this.amount_due() + own, 0), 2);
	},

	refresh_amount() {
		if (this.$bar && !this.edited) {
			this.$bar.find(".helcim-amount").val(this.default_amount().toFixed(2));
		}
	},

	on_paid_amount(frm) {
		if (this.context && this.context.enabled && this.frm === frm && !this.is_settled()) {
			this.refresh_amount();
		}
	},

	/**
	 * The amount on the Helcim line comes from the server after approval. ERPNext
	 * fills it in when the cashier picks that line, which looks like a payment
	 * that has not happened. On a sale, picking it goes to the charge button.
	 */
	intercept_mode_tile($left) {
		const modes = $left.find(".payment-modes").get(0);
		if (!modes || modes._helcim_intercept) {
			return;
		}
		modes._helcim_intercept = true;
		modes.addEventListener(
			"click",
			(event) => {
				const tile = event.target.closest(".mode-of-payment");
				if (!tile || !this.context) {
					return;
				}
				if (this.not_set_up()) {
					if (tile.getAttribute("data-mode") === this.sanitize(this.context.mode_of_payment)) {
						event.stopImmediatePropagation();
						event.preventDefault();
						frappe.msgprint({
							title: __("Helcim payment"),
							message: this.context.message,
							indicator: "orange",
						});
					}
					return;
				}
				if (!this.context.enabled || this.frm.doc.is_return) {
					return;
				}
				if (tile.getAttribute("data-mode") === this.sanitize(this.context.mode_of_payment)) {
					event.stopImmediatePropagation();
					event.preventDefault();
					this.$bar && this.$bar.find(".helcim-charge:visible").trigger("focus");
				}
			},
			true
		);
	},

	/** An amount on the Helcim line with no approved charge is not a payment. */
	clear_unpaid_amount() {
		const row = this.mode_row();
		if (row && flt(row.amount) > 0) {
			return frappe.model.set_value(row.doctype, row.name, "amount", 0);
		}
		return Promise.resolve();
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

	/** The server reads the saved draft, and the page reloads it after approval. */
	async save_draft() {
		if (this.frm.is_dirty()) {
			await this.frm.save();
		}
	},

	async charge() {
		if (this._sending) {
			return;
		}
		const amount = flt(this.$bar.find(".helcim-amount").val(), 2);
		if (amount <= 0) {
			frappe.msgprint(__("Enter an amount to charge on Helcim."));
			return;
		}
		if (amount > this.default_amount()) {
			frappe.msgprint(__("Only {0} is left to pay on this sale.", [this.money(this.default_amount())]));
			return;
		}
		await this.send("start_purchase", __("Sending the amount to the Helcim reader..."), {
			amount,
			terminal: this.selected_terminal(),
		});
	},

	async refund() {
		if (this._sending) {
			return;
		}
		const amount = flt(this.$bar.find(".helcim-amount").val(), 2);
		if (amount <= 0) {
			frappe.msgprint(__("Enter an amount to refund to the card."));
			return;
		}
		await this.send("refund_return", __("Sending the refund to Helcim..."), {
			amount,
			terminal: this.selected_terminal(),
		});
	},

	async send(method, freeze_message, args) {
		const frm = this.frm;
		this._sending = true;
		try {
			if (!frm.doc.is_return) {
				await this.clear_unpaid_amount();
			}
			await this.save_draft();
			const response = await frappe.call({
				method: `helcim_integration.api.pos.${method}`,
				args: { pos_invoice: frm.doc.name, invoice_doctype: frm.doc.doctype, ...args },
				freeze: true,
				freeze_message,
			});
			const message = response.message || {};
			if (message.status && message.status !== "Pending") {
				this.on_update(message);
				return;
			}
			if (message.transaction) {
				this.context.latest = { ...message, name: message.transaction };
				this.show_state();
				if (message.uncertain) {
					this.set_status(
						__("Helcim did not answer. The reader may still have the charge. Checking. Do not send it again."),
						"orange"
					);
				}
			}
		} catch (error) {
			// frappe.call has already shown the server's message.
			this.edited = false;
			await this.setup(frm);
		} finally {
			this._sending = false;
		}
	},

	wait_for(transaction) {
		this.stop_polling();
		this.transaction = transaction;
		this.set_waiting(true);
		let asking = false;
		// Two seconds is the fallback when webhooks cannot reach this site.
		this._timer = setInterval(() => {
			if (asking) {
				return;
			}
			if (!this.$bar || !this.$bar.is(":visible")) {
				// The cashier left this sale. The minute sweep takes over.
				this.stop_polling();
				return;
			}
			asking = true;
			frappe
				.call({
					method: "helcim_integration.api.pos.get_status",
					args: { transaction },
				})
				.then((response) => {
					const message = response.message || {};
					if (message.status && message.status !== "Pending" && this.transaction === transaction) {
						this.on_update(message);
					}
				})
				.always(() => (asking = false));
		}, 2000);
	},

	stop_polling() {
		if (this._timer) {
			clearInterval(this._timer);
			this._timer = null;
		}
		this.set_waiting(false);
	},

	/** Changes made now would be lost when the approved payment is loaded. */
	set_waiting(waiting) {
		$(".point-of-sale-app").toggleClass("helcim-waiting", !!waiting);
		if (this.$bar) {
			this.$bar.find(".helcim-stop").toggle(!!waiting);
			this.$bar.find(".helcim-ping").toggleClass("hidden", !!waiting);
			this.$bar.find(".helcim-charge, .helcim-amount, .helcim-terminal").prop("disabled", !!waiting);
		}
	},

	stop_waiting() {
		// This only stops the POS spinner. The reader can still approve, and the
		// minute sweep will pick that up. It does not send a second purchase.
		this.stop_polling();
		this.set_status(
			__("Stopped waiting here. The reader may still finish. Recheck before charging again."),
			"orange"
		);
	},

	recheck() {
		const name = this.transaction || this.latest().name;
		if (!name) {
			frappe.msgprint(__("There is no Helcim attempt to recheck."));
			return;
		}
		frappe
			.call({
				method: "helcim_integration.api.pos.recheck_transaction",
				args: { transaction: name },
				freeze: true,
				freeze_message: __("Asking Helcim for the result..."),
			})
			.then((response) => {
				const message = response.message || {};
				if (message.status === "Pending") {
					this.set_status(__("Helcim has no result yet."), "orange");
					this.wait_for(name);
					return;
				}
				this._handled = null;
				this.on_update({ ...message, rechecked: 1 });
			});
	},

	ping() {
		const terminal = this.selected_terminal();
		if (!terminal) {
			frappe.msgprint(__("Choose a Helcim reader first."));
			return;
		}
		frappe
			.call({
				method: "helcim_integration.api.pos.ping_terminal",
				args: { terminal },
				freeze: true,
				freeze_message: __("Pinging the reader..."),
			})
			.then((response) => {
				const message = response.message || {};
				this.set_status(
					message.ok
						? __("Ping sent to {0}.", [message.nickname || message.device_code])
						: __("The reader did not accept the ping.")
				);
			});
	},

	on_update(data) {
		if (!data || !this.frm || (data.invoice && data.invoice !== this.frm.doc.name)) {
			return;
		}
		if (data.status === "Pending") {
			return;
		}
		// Polling and realtime both report the result. Show it once.
		const key = `${data.transaction}::${data.status}`;
		if (this._handled === key) {
			return;
		}
		this._handled = key;
		this.stop_polling();
		this.context.latest = { ...data, name: data.transaction };

		if (this.is_done(data.status)) {
			frappe.show_alert({
				message: data.orphan_approval
					? data.message
					: data.late_approval
					? __("The card was approved after the wait. Do not charge this sale again.")
					: this.frm.doc.is_return
					? __("The card was refunded.")
					: __("Card payment approved."),
				indicator: data.orphan_approval ? "orange" : "green",
			});
			if (data.orphan_approval) {
				this.show_state();
			} else {
				this.reload();
			}
			return;
		}
		const rechecked = data.rechecked || data.status !== "Timed Out";
		this.context.latest.rechecked = rechecked;
		frappe.show_alert({
			message: __("Card payment: {0}", [__(data.status)]),
			indicator: data.status === "Timed Out" ? "orange" : "red",
		});
		this.show_state();
	},

	/** Load the saved payment, then redraw the payment lines and totals. */
	async reload() {
		const frm = this.frm;
		await frm.reload_doc();
		const payment = window.cur_pos && window.cur_pos.payment;
		if (payment && this.frm === frm && $(".payment-container").is(":visible")) {
			payment.selected_mode = "";
			payment.render_payment_mode_dom();
			payment.update_totals_section(frm.doc);
			this.show_state();
		}
	},

	set_status(text, color) {
		if (this.$bar) {
			this.$bar
				.find(".helcim-status")
				.text(text || "")
				.css("color", color ? `var(--text-on-${color}, var(--text-color))` : "var(--text-muted)");
		}
	},
};
