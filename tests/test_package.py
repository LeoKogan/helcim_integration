"""The app tree is valid JSON and exposes the Frappe v16 hooks bench expects."""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_hooks_match_the_v16_pos_contract():
	import helcim_integration
	from helcim_integration import hooks

	assert helcim_integration.__version__ == "0.2.0"
	assert hooks.required_apps == ["frappe", "erpnext", "payments"]
	assert hooks.page_js["point-of-sale"].endswith("pos_helcim.js")
	assert hooks.doc_events["POS Invoice"]["before_submit"].endswith("before_submit")
	assert hooks.doc_events["Sales Invoice"]["before_cancel"].endswith("before_cancel")
	assert "helcim_integration.tasks.poll_pending.sweep_pending" in hooks.scheduler_events["cron"]["*/1 * * * *"]
	joined = json.dumps(hooks.page_renderer) + json.dumps(hooks.before_request)
	assert "terminal-payments" not in joined or "www_router" in joined
	assert "retail" not in json.dumps(hooks.required_apps)


def test_every_json_file_parses_and_fixtures_do_not_copy_reference_no():
	files = list((ROOT / "helcim_integration").rglob("*.json"))
	assert files
	for path in files:
		json.loads(path.read_text())
	fixtures = json.loads((ROOT / "helcim_integration" / "fixtures" / "custom_field.json").read_text())
	fieldnames = {row["fieldname"] for row in fixtures}
	assert "reference_no" not in fieldnames
	assert "helcim_transaction" in fieldnames
	assert "helcim_transaction_id" in fieldnames
	assert all(row["no_copy"] == 1 for row in fixtures)


def test_source_has_no_live_token_assignment():
	banned = ("sk_live_", "api-token-live", "whsec_live_")
	for path in (ROOT / "helcim_integration").rglob("*"):
		if path.suffix not in {".py", ".js", ".json", ".md", ".txt", ".toml"}:
			continue
		text = path.read_text(errors="ignore")
		for marker in banned:
			assert marker not in text
