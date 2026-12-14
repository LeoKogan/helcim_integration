"""Transaction rules: one pending charge, late approval, split tender, refunds."""

import pytest

from helcim_integration.api.state import (
	APPROVED,
	CANCELLED,
	PENDING,
	PURCHASE,
	REFUND,
	REFUNDED,
	TIMED_OUT,
	assert_can_start_purchase,
	classify_approval,
	decide_poll_update,
	decide_timeout,
	evaluate_submission,
	is_debit_card,
	make_invoice_number,
	pick_transaction,
	plan_card_return,
	reconcile_rows,
	redact_payload,
	sanitize_card_number,
	select_supporting_transactions,
)


def purchase(**overrides):
	row = {
		"name": "HCT-1",
		"transaction_type": PURCHASE,
		"status": APPROVED,
		"amount": 30,
		"invoice_doctype": "POS Invoice",
		"invoice": "POS-1",
		"rechecked": 0,
	}
	row.update(overrides)
	return row


def test_invoice_numbers_are_short_and_unique():
	first = make_invoice_number("ACC-PSINV-2026-00042", 1, [])
	second = make_invoice_number("ACC-PSINV-2026-00042", 1, [first])
	assert len(first) <= 20
	assert first != second
	assert " " not in first
	assert first.endswith("-A1") or "-A" in first


def test_one_pending_and_no_second_charge_after_approval_or_unchecked_timeout():
	assert_can_start_purchase([], device_has_pending=False, amount=10)
	with pytest.raises(ValueError, match="in progress"):
		assert_can_start_purchase([], device_has_pending=True, amount=10)
	with pytest.raises(ValueError, match="approved"):
		assert_can_start_purchase([purchase()], device_has_pending=False, amount=10)
	with pytest.raises(ValueError, match="Recheck"):
		assert_can_start_purchase(
			[purchase(status=TIMED_OUT, rechecked=0)],
			device_has_pending=False,
			amount=10,
		)
	assert_can_start_purchase(
		[purchase(status=TIMED_OUT, rechecked=1), purchase(name="HCT-2", status=CANCELLED)],
		device_has_pending=False,
		amount=10,
	)


def test_late_approval_applies_on_a_draft_and_never_means_charge_again():
	late = decide_poll_update(current_status=TIMED_OUT, helcim_status="APPROVED", invoice_docstatus=0)
	assert late.apply_payment
	assert late.late_approval
	assert late.new_status == APPROVED
	assert "Do not charge again" in late.message

	orphan = decide_poll_update(current_status=TIMED_OUT, helcim_status="APPROVED", invoice_docstatus=1)
	assert orphan.orphan
	assert not orphan.apply_payment
	assert "not charge" in orphan.message.lower() or "Do not" in orphan.message

	held = decide_poll_update(
		current_status=TIMED_OUT,
		helcim_status="APPROVED",
		other_attempts=[purchase(name="HCT-9", status=PENDING)],
	)
	assert held.hold
	assert not held.apply_payment

	assert classify_approval(invoice_docstatus=0, payment_already_applied=True, other_attempts=[]) == "already_applied"


def test_timeout_only_when_pending_and_helcim_has_no_result():
	assert decide_timeout(current_status=PENDING, age_seconds=121, timeout_seconds=120, helcim_has_result=False)
	assert not decide_timeout(current_status=PENDING, age_seconds=121, timeout_seconds=120, helcim_has_result=True)
	assert not decide_timeout(current_status=APPROVED, age_seconds=500, timeout_seconds=120, helcim_has_result=False)


def test_split_tender_guard_checks_only_the_helcim_amount():
	ok = evaluate_submission(helcim_amount=30, transactions=[purchase(amount=30)], is_return=False)
	assert ok.ok
	short = evaluate_submission(helcim_amount=30, transactions=[purchase(amount=20)], is_return=False)
	assert not short.ok
	cash_only = evaluate_submission(helcim_amount=0, transactions=[], is_return=False)
	assert cash_only.ok
	declined = evaluate_submission(
		helcim_amount=30,
		transactions=[purchase(status="Declined")],
		is_return=False,
	)
	assert not declined.ok
	waiting = evaluate_submission(
		helcim_amount=30,
		transactions=[purchase(status=PENDING)],
		is_return=False,
	)
	assert "pending" in waiting.message.lower()


def test_return_requires_a_refund_and_ignores_a_foreign_approval():
	refund = {
		"name": "HCT-R",
		"transaction_type": REFUND,
		"status": REFUNDED,
		"amount": 30,
		"invoice_doctype": "POS Invoice",
		"invoice": "RET-1",
	}
	result = evaluate_submission(helcim_amount=-30, transactions=[refund], is_return=True)
	assert result.ok
	missing = evaluate_submission(helcim_amount=-30, transactions=[], is_return=True)
	assert not missing.ok

	foreign = purchase(invoice="OTHER")
	supporting = select_supporting_transactions(
		[foreign, purchase()],
		doctype="POS Invoice",
		name="POS-1",
		is_consolidated=False,
		referenced_pos_invoices=[],
	)
	assert [row["name"] for row in supporting] == ["HCT-1"]


def test_consolidated_sales_invoice_uses_the_pos_invoice_links():
	rows = select_supporting_transactions(
		[purchase(), purchase(name="HCT-2", invoice="POS-2", amount=15)],
		doctype="Sales Invoice",
		name="SINV-1",
		is_consolidated=True,
		referenced_pos_invoices=["POS-1"],
	)
	result = evaluate_submission(helcim_amount=30, transactions=rows, is_return=False, is_consolidated=True)
	assert result.ok
	assert len(rows) == 1


def test_interac_refund_plan_and_open_batch_void():
	assert is_debit_card("DB")
	assert is_debit_card("in")
	assert not is_debit_card("MC")
	assert plan_card_return(card_type="MC", is_full_amount=True, batch_closed=False) == "reverse"
	assert plan_card_return(card_type="DB", is_full_amount=True, batch_closed=False) == "reverse"
	assert plan_card_return(card_type="DB", is_full_amount=True, batch_closed=True) == "debit_refund"
	# Helcim refunds debit on the reader only after the batch closes.
	assert plan_card_return(card_type="DB", is_full_amount=False, batch_closed=False) == "debit_wait"
	assert plan_card_return(card_type="DB", is_full_amount=True, batch_closed=None) == "unknown"
	assert plan_card_return(card_type="VI", is_full_amount=False, batch_closed=None) == "refund"
	assert plan_card_return(card_type="VI", is_full_amount=False, batch_closed=True) == "refund"
	assert plan_card_return(card_type="MC", is_full_amount=True, batch_closed=None) == "unknown"


def test_card_data_is_masked_and_tokens_are_dropped():
	assert sanitize_card_number("5454545454545454") == "545454******5454"
	assert sanitize_card_number("5454545454") == "545454******5454"
	stored = redact_payload(
		{"transactionId": 10, "cardToken": "secret-token", "cardNumber": "4111111111111111", "status": "APPROVED"}
	)
	assert "secret-token" not in stored
	assert "4111111111111111" not in stored
	assert "411111******1111" in stored


def test_poll_prefers_the_approved_row_for_our_invoice_number():
	chosen = pick_transaction(
		[
			{"invoiceNumber": "A-1", "status": "DECLINED", "amount": 10, "transactionId": 1},
			{"invoiceNumber": "A-1", "status": "APPROVED", "amount": 10, "transactionId": 2},
			{"invoiceNumber": "OTHER", "status": "APPROVED", "amount": 10, "transactionId": 3},
		],
		invoice_number="A-1",
		amount=10,
	)
	assert chosen["transactionId"] == 2


def test_reconciliation_flags_orphans_mismatches_and_missing_refunds():
	issues = reconcile_rows(
		[
			{"transactionId": 1, "status": "APPROVED", "amount": 10, "type": "purchase", "invoiceNumber": "A"},
			{"transactionId": 2, "status": "APPROVED", "amount": 4, "type": "refund", "invoiceNumber": "B"},
			{"transactionId": 9, "status": "APPROVED", "amount": 3, "type": "purchase", "invoiceNumber": "Z"},
		],
		[
			{"name": "L1", "transaction_id": "1", "status": "Approved", "transaction_type": "Purchase", "amount": 10, "invoice_number": "A"},
			{"name": "L2", "transaction_id": "2", "status": "Approved", "transaction_type": "Purchase", "amount": 5, "invoice_number": "B"},
			{"name": "L3", "transaction_id": "8", "status": "Approved", "transaction_type": "Purchase", "amount": 1, "invoice_number": "C"},
		],
	)
	codes = {issue["code"] for issue in issues}
	assert "Orphan On Helcim" in codes
	assert "Amount Mismatch" in codes
	assert "Refund Missing" in codes
	assert "Missing On Helcim" in codes
