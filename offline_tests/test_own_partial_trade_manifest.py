import json
from dataclasses import replace
from uuid import uuid4

import pytest

from function.trade_run import LIMIT_PARTIAL_CANCEL, TradeRun, trade_journal


@pytest.fixture
def load_manifest(tmp_path, monkeypatch):
    monkeypatch.setenv("BUZZING_ENV", "preview")
    monkeypatch.setenv("BUZZING_TESTDATA", "ci_tester")
    path = tmp_path / "trade.json"

    def load(**overrides):
        spec = {
            "run_id": str(uuid4()),
            "environment": "preview",
            "venue": "buzzing",
            "start": "2026-12-01T00:00:00+00:00",
            "end": "2026-12-01T01:00:00+00:00",
            "scenario": LIMIT_PARTIAL_CANCEL,
            "side": "BUY",
            "order_type": "LIMIT",
            "funding": "cash",
            "select_from_volume": True,
            **overrides,
        }
        path.write_text(json.dumps(spec), encoding="utf-8")
        return TradeRun.from_file(path, check_window=False)

    return load


def test_volume_partial_can_defer_budget_to_current_book_without_a_cap(load_manifest, tmp_path):
    run = load_manifest()

    assert run.partial_budget_cap_raw == 0
    assert run.budget_raw == 0
    assert replace(run, selected_budget_raw=12_000_000).budget_raw == 12_000_000

    journal_dir = tmp_path / "journal"
    with trade_journal(journal_dir, run):
        pass
    journal = (journal_dir / f"{run.run_id}.jsonl").read_text(encoding="utf-8")
    entry = json.loads(journal.splitlines()[0])
    assert entry["max_budget_raw"] is None
    assert entry["budget_raw"] == 0


def test_explicit_cap_stays_supported_and_cannot_consume_the_required_reserve(load_manifest):
    assert load_manifest(max_budget_raw="5000000").partial_budget_cap_raw == 5_000_000
    assert load_manifest(select_from_volume=False, max_budget_raw="5000000").partial_budget_cap_raw == 5_000_000

    with pytest.raises(ValueError, match="max_budget_raw"):
        load_manifest(max_budget_raw="1000000")


@pytest.mark.parametrize("overrides", [
    {"environment": "prod"},
    {"funding": "credit"},
    {"budget_raw": "2000000"},
    {"market_id": "4828026"},
])
def test_uncapped_dynamic_partial_still_uses_preview_cash_and_resolves_its_own_market(load_manifest, overrides):
    with pytest.raises(ValueError):
        load_manifest(**overrides)
