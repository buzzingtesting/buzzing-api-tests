from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest

from function import polymarket_trade
from function.settings import load_test_data


def btc_event(market_id):
    return {
        "id": f"10{market_id}",
        "title": "BTC Up or Down 15m",
        "type": "polymarket",
        "status": "active",
        "cadence": "15m",
        "end_time": 2_000_000_000,
        "market_count": 1,
        "markets": [{
            "market": {
                "id": market_id,
                "market_type": "polymarket",
                "outcome_kind": "binary",
                "outcome_count": 2,
                "condition_id": f"condition-{market_id}",
            },
            "options": [
                {"outcome_label": outcome, "position_id": f"{market_id}-{outcome}"}
                for outcome in ("UP", "DOWN")
            ],
        }],
    }


@pytest.mark.parametrize("case", ["same_page", "later_page", "closed", "no_depth", "allowlist"])
def test_btc_buy_pages_through_loop_and_rechecks_before_prepare(monkeypatch, case):
    first, second = btc_event("1"), btc_event("2")
    eth = {**btc_event("3"), "title": "ETH Up or Down 15m"}
    sport = {**btc_event("4"), "is_sport": True}
    markets = {event["id"]: event["markets"] for event in (first, second)}
    next_cursor = "loop-next+page/="
    pages = {
        None: {
            "items": [first, second] if case == "same_page" else [first],
            "has_more": True,
            "next_cursor": next_cursor,
        },
        next_cursor: {
            "items": [first, eth, sport, second],
            "has_more": False,
        },
    }
    quotes = {
        "1-DOWN": iter(["10000", "1"]),
        "2-DOWN": iter(["10000", "1" if case == "no_depth" else "3"]),
    }
    requests = []
    detail_calls = []
    selected_for_order = []
    evidence = []

    def serve(request):
        assert request.method == "GET"
        path, query = request.url.path, request.url.params
        requests.append((path, dict(query)))
        if path == "/api/v1/events/filter":
            return httpx.Response(200, json=pages[query.get("cursor")])
        if path.startswith("/api/v1/event/") and path.endswith("/markets"):
            event_id = path.split("/")[-2]
            detail = markets[event_id]
            if case == "closed" and event_id == first["id"] and event_id in detail_calls:
                child = detail[0]
                detail = [{**child, "market": {**child["market"], "accepting_orders": False}}]
            detail_calls.append(event_id)
            return httpx.Response(200, json={"markets": detail})
        assert path == "/api/v1/orderbook/depth"
        assert query["source"] == "polymarket"
        token_id = query["position_id"]
        return httpx.Response(200, json={
            "position_id": token_id,
            "asks": [{"price": "0.5", "total_qty": next(quotes[token_id])}],
        })

    def place_order(_client, _run, _uid, _signer, _maker, _record, selected, _neg_risk, payload):
        selected_for_order.append(selected["market_id"])
        assert payload == {"side": "BUY", "total_budget": "1500000"}
        return {"filled_quantity": "2.75", "logical_order_id": "logical", "order_id": "order"}

    def record(**fields):
        evidence.append(fields)

    monkeypatch.setattr(polymarket_trade, "sample", lambda items, _: list(items))
    monkeypatch.setattr(polymarket_trade, "time", lambda: 1_900_000_000)
    monkeypatch.setattr(polymarket_trade, "check_cash_buy_capacity", lambda *_: None)
    monkeypatch.setattr(polymarket_trade, "read_cash_position", lambda *_: (0, {}))
    monkeypatch.setattr(polymarket_trade, "execute_polymarket_order", place_order)

    run = SimpleNamespace(price=Decimal("1"), budget_raw=1_500_000, funding="cash",
                          market_ids=("1", "3") if case == "allowlist" else (),
                          outcome="DOWN", check_window=lambda: None)
    list_params = load_test_data()["market_cases"]["crypto_loop"]["list_params"]
    with httpx.Client(base_url="https://preview.invalid", transport=httpx.MockTransport(serve)) as client:
        if case in {"same_page", "later_page", "closed"}:
            fill = polymarket_trade.execute_btc_buy(client, run, "user", "signer", "maker", record, list_params)
            assert selected_for_order == ["2"]
            assert fill.selection["position_id"] == "2-DOWN"
            assert fill.selection["list_source"] == "Loop"
        else:
            with pytest.raises(pytest.skip.Exception, match="卖盘不足以覆盖"):
                polymarket_trade.execute_btc_buy(client, run, "user", "signer", "maker", record, list_params)
            assert not selected_for_order

    expected_query = {"page_size": "10", "recurring_only": "true"}
    expected_lists = [expected_query]
    if case != "same_page":
        expected_lists.append({**expected_query, "cursor": next_cursor})
        next_request = requests.index(("/api/v1/events/filter", expected_lists[1]))
        assert requests[:next_request].count((f"/api/v1/event/{first['id']}/markets", {})) == 2
    assert [query for path, query in requests if path == "/api/v1/events/filter"] == expected_lists
    assert detail_calls.count(first["id"]) == 2
    rechecks = [row for row in evidence if row["stage"] == "btc_buy_depth_rechecked"]
    if case == "closed":
        assert any(row["stage"] == "market_ineligible" and row["market_id"] == "1" for row in evidence)
        assert [row["market_id"] for row in rechecks] == ["2"]
        return
    if case == "allowlist":
        assert [row["market_id"] for row in rechecks] == ["1"]
        assert second["id"] not in detail_calls
        return
    assert [row["market_id"] for row in rechecks] == ["1", "2"]
    assert rechecks[0]["initial_eligible_quote"] == "5000.0"
    assert rechecks[0]["eligible_quote"] == "0.5"
    assert rechecks[0]["budget"] == "1.500000"
