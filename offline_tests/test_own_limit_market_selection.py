from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest

from function import trade_market
from function.trade_market import select_volume_limit_market
from function.trade_run import LIMIT_BUY, LIMIT_PARTIAL_CANCEL, TradeRun


def orderbook_event(event_id, *market_volumes):
    event = {
        "id": event_id,
        "title": f"Event {event_id}",
        "type": "orderbook",
        "status": "active",
        "end_time": int((datetime.now(timezone.utc) + timedelta(hours=1)).timestamp()),
        "neg_risk": False,
        "market_count": len(market_volumes),
    }
    markets = [
        {
            "id": market_id,
            "event_id": event_id,
            "condition_id": f"condition-{market_id}",
            "market_type": "orderbook",
            "outcome_kind": "binary",
            "outcome_count": 2,
            "accepting_orders": True,
            "closed": False,
            "volume_clob": volume,
            "options": [
                {"outcome_label": "Yes", "position_id": f"{market_id}1", "last_trade_price": "0.504"},
                {"outcome_label": "No", "position_id": f"{market_id}2", "last_trade_price": "0.504"},
            ],
        }
        for market_id, volume in market_volumes
    ]
    return {
        **event,
        "markets": [{"market": market, "options": market["options"]} for market in markets],
    }, {"event": event, "markets": markets}


def select_from_mock(scenario, params, pages, details, asks, *, cap=0):
    now = datetime.now(timezone.utc)
    run = TradeRun(
        run_id="selection-test", account="ci_tester", funding="cash", batch_id="",
        start=now - timedelta(minutes=1), end=now + timedelta(minutes=1),
        scenario=scenario, partial_budget_cap_raw=cap, select_from_volume=True,
    )
    fetched = []
    evidence = []

    def serve(request):
        assert request.method == "GET"
        path, query = request.url.path, request.url.params
        fetched.append((path, dict(query)))
        if path == "/api/v1/events/filter":
            return httpx.Response(200, json=pages[(query["sort_by"], query.get("cursor"))])
        if path.startswith("/api/v1/orderbook/events/"):
            return httpx.Response(200, json=details[path.rsplit("/", 1)[-1]])
        if path == "/api/v1/orderbook/depth":
            token = query["position_id"]
            assert query["source"] == "orderbook"
            return httpx.Response(200, json={"position_id": token, "asks": asks.get(token, [])})
        assert path == "/api/v1/orderbook/buying-power"
        return httpx.Response(200, json={"balance": "10000000", "buying_power": "10000000"})

    def record(**fields):
        evidence.append(fields)

    with httpx.Client(base_url="https://preview.invalid", transport=httpx.MockTransport(serve)) as client:
        try:
            market, approved = select_volume_limit_market(client, run, params, record)
        except pytest.skip.Exception as error:
            pytest.fail(f"market selection unexpectedly skipped: {error}", pytrace=False)
    return market, approved, fetched, evidence


@pytest.mark.parametrize(("scenario", "budget"), [(LIMIT_BUY, 3_000_000), (LIMIT_PARTIAL_CANCEL, 4_000_000)])
def test_active_limit_checks_next_binary_child_when_first_book_has_no_asks(scenario, budget):
    event, detail = orderbook_event("1", ("101", "100000000"), ("102", "10000000"))
    market, selected, fetched, evidence = select_from_mock(
        scenario, {"page_size": 30},
        {("volume", None): {"items": [event]}, ("liquidity", None): {"items": []}, ("top_picks", None): {"items": []}},
        {"1": detail},
        {
            "1022": [{"price": "0.50", "total_qty": "6000000"}],
        },
    )
    assert market == {"condition_id": "condition-102", "token_id": "1022"}
    assert selected.price == Decimal("0.50")
    assert selected.budget_raw == budget
    assert [query["sort_by"] for path, query in fetched if path == "/api/v1/events/filter"] == ["volume"]
    assert next(row for row in evidence if row["stage"] == "market_selected")["market_id"] == "102"


@pytest.mark.parametrize(("scenario", "budget"), [(LIMIT_BUY, 3_000_000), (LIMIT_PARTIAL_CANCEL, 5_730_000)])
def test_limit_uses_current_ask_and_no_default_partial_cap(scenario, budget):
    event, detail = orderbook_event("1", ("101", "100000000"))
    detail["markets"][0]["options"][0]["last_trade_price"] = "0.21"
    market, selected, _, _ = select_from_mock(
        scenario, {"page_size": 30},
        {("volume", None): {"items": [event]}}, {"1": detail},
        {"1011": [{"price": "0.22", "total_qty": "21500000"}]},
    )

    assert market["token_id"] == "1011"
    assert selected.price == Decimal("0.22")
    assert selected.budget_raw == budget


def test_full_limit_uses_lowest_ask_level_that_covers_budget():
    event, detail = orderbook_event("1", ("101", "100000000"))
    _, selected, _, _ = select_from_mock(
        LIMIT_BUY, {"page_size": 30},
        {("volume", None): {"items": [event]}}, {"1": detail},
        {"1011": [
            {"price": "0.22", "total_qty": "10000000"},
            {"price": "0.25", "total_qty": "4000000"},
        ]},
    )

    assert selected.price == Decimal("0.25")
    assert selected.budget_raw == 3_000_000


def test_partial_limit_respects_explicit_cap(monkeypatch):
    monkeypatch.setattr(trade_market, "sample", lambda items, _: list(items))
    event, detail = orderbook_event("1", ("101", "100000000"))
    market, selected, _, evidence = select_from_mock(
        LIMIT_PARTIAL_CANCEL, {"page_size": 30},
        {("volume", None): {"items": [event]}}, {"1": detail},
        {
            "1011": [{"price": "0.22", "total_qty": "21500000"}],
            "1012": [{"price": "0.25", "total_qty": "8000000"}],
        },
        cap=5_000_000,
    )

    assert market["token_id"] == "1012"
    assert selected.budget_raw == 3_000_000
    assert any(row["stage"] == "own_limit_candidate_excluded" and row.get("max_budget_raw") == 5_000_000
               for row in evidence)


def test_active_limit_consults_top_picks_after_liquidity_without_rechecking_events():
    old_event, old_detail = orderbook_event("1", ("101", "100000000"))
    new_event, new_detail = orderbook_event("2", ("201", "10000000"))
    market, _, fetched, evidence = select_from_mock(
        LIMIT_BUY, {"page_size": 30, "cursor": "volume-resume"},
        {
            ("volume", "volume-resume"): {"items": [old_event]},
            ("liquidity", None): {"items": [old_event], "has_more": True, "next_cursor": "liquidity-next"},
            ("liquidity", "liquidity-next"): {"items": []},
            ("top_picks", None): {"items": [old_event, new_event]},
        },
        {"1": old_detail, "2": new_detail},
        {"2012": [{"price": "0.50", "total_qty": "6000000"}]},
    )

    assert market["token_id"] == "2012"
    assert [(query["sort_by"], query.get("cursor")) for path, query in fetched if path == "/api/v1/events/filter"] == [
        ("volume", "volume-resume"), ("liquidity", None), ("liquidity", "liquidity-next"), ("top_picks", None),
    ]
    assert [path.rsplit("/", 1)[-1] for path, _ in fetched if path.startswith("/api/v1/orderbook/events/")] == [
        "1", "2",
    ]
    assert next(row for row in evidence if row["stage"] == "market_selected")["sort_by"] == "top_picks"
