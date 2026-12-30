"""Configured card-terminal wait and the migration to a 30-second default."""

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from helcim_integration.api.client import HelcimAPIError
from helcim_integration.api.pos import get_pos_context, get_status, start_purchase
from helcim_integration.api.state import PENDING, decide_timeout
from helcim_integration.patches.v0_2 import set_default_terminal_timeout
from helcim_integration.tasks.poll_pending import sweep_pending
from tests.test_pos_flow import site  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
	"stored,expected",
	[
		("missing", 30),
		(None, 30),
		("", 30),
		("0", 30),
		(0, 30),
		("120", 30),
		(120, 30),
		("30", "30"),
		("60", "60"),
		("180", "180"),
	],
)
def test_patch_updates_only_old_default_or_empty(site, monkeypatch, stored, expected):  # noqa: F811
	frappe, _stub, _invoice = site
	settings = frappe.get_doc("Helcim Settings", "Helcim Settings")
	if stored == "missing":
		delattr(settings, "timeout_seconds")
	else:
		settings.timeout_seconds = stored
	writes = []

	def set_single_value(doctype, fieldname, value):
		writes.append((doctype, fieldname, value))
		setattr(frappe.get_doc(doctype, doctype), fieldname, value)

	monkeypatch.setattr(frappe.db, "get_singles_dict", lambda doctype: frappe.get_doc(doctype, doctype).as_dict(), raising=False)
	monkeypatch.setattr(frappe.db, "set_single_value", set_single_value, raising=False)
	set_default_terminal_timeout.execute()
	assert settings.timeout_seconds == expected
	assert settings.http_timeout_seconds == 30
	first = list(writes)
	set_default_terminal_timeout.execute()
	assert writes == first


def test_default_and_patch_are_declared():
	data = json.loads(
		(ROOT / "helcim_integration/helcim_integration/doctype/helcim_settings/helcim_settings.json").read_text()
	)
	field = next(f for f in data["fields"] if f["fieldname"] == "timeout_seconds")
	assert field["default"] == "30"
	patches = (ROOT / "helcim_integration/patches.txt").read_text()
	assert "helcim_integration.patches.v0_2.set_default_terminal_timeout" in patches.split("[post_model_sync]")[1]


@pytest.mark.parametrize(
	"configured,limit",
	[(None, 30), ("", 30), (0, 30), (-1, 30), (30, 30), (45, 45), (180, 180)],
)
def test_pos_and_polling_use_the_configured_timeout(site, configured, limit):  # noqa: F811
	frappe, _stub, _invoice = site
	frappe.get_doc("Helcim Settings", "Helcim Settings").timeout_seconds = configured
	assert get_pos_context("ACC-PSINV-2026-00042")["timeout_seconds"] == limit
	started = start_purchase("ACC-PSINV-2026-00042", 12.5)
	doc = frappe.get_doc("Helcim Transaction", started["transaction"])

	current = datetime(2026, 12, 12, 18, 0, 0)
	doc.creation = str(current - timedelta(seconds=limit - 1))
	assert get_status(doc.name)["status"] == "Pending"
	doc.creation = str(current - timedelta(seconds=limit))
	assert get_status(doc.name)["status"] == "Timed Out"


def test_background_sweep_uses_configured_timeout(site):  # noqa: F811
	frappe, _stub, _invoice = site
	frappe.get_doc("Helcim Settings", "Helcim Settings").timeout_seconds = 90
	started = start_purchase("ACC-PSINV-2026-00042", 12.5)
	doc = frappe.get_doc("Helcim Transaction", started["transaction"])
	doc.creation = "2026-12-12 17:59:00"
	sweep_pending()
	assert doc.status == "Pending"
	doc.last_polled_at = "2026-12-12 17:59:30"
	doc.creation = "2026-12-12 17:58:00"
	sweep_pending()
	assert doc.status == "Timed Out"


def test_failed_helcim_lookup_does_not_time_out(site, monkeypatch):  # noqa: F811
	frappe, stub, _invoice = site
	frappe.get_doc("Helcim Settings", "Helcim Settings").timeout_seconds = 30
	started = start_purchase("ACC-PSINV-2026-00042", 12.5)
	doc = frappe.get_doc("Helcim Transaction", started["transaction"])
	doc.creation = "2026-12-12 17:00:00"

	def fail(**kwargs):
		raise HelcimAPIError("Could not reach Helcim.", status_code=None)

	monkeypatch.setattr(stub, "list_card_transactions", fail)
	assert get_status(doc.name)["status"] == "Pending"
	assert not decide_timeout(current_status=PENDING, age_seconds=29, timeout_seconds=0, helcim_has_result=False)
	assert decide_timeout(current_status=PENDING, age_seconds=30, timeout_seconds=0, helcim_has_result=False)
