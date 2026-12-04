from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest

from function.polymarket_sports_trade import select_sports_draw


LIST_PARAMS = {"group_by": "day", "page": 1, "page_size": 20, "sport": "soccer"}
DETAIL_PARAMS = {"layout": "blocks", "blocks_version": 1, "lang": "en-US"}
CONFIG = {"list_params": LIST_PARAMS, "detail_params": DETAIL_PARAMS}
RUN = SimpleNamespace(budget_raw=1_300_000)


def soccer_match(match_id, *, status="scheduled"):
    return {
        "id": match_id,
        "event_id": 100 + match_id,
        "status": status,
        "home_team": {"name": f"Home {match_id}"},
        "away_team": {"name": f"Away {match_id}"},
    }


def grouped_page(page, total, *groups):
    return {
        "page": page,
        "page_size": LIST_PARAMS["page_size"],
        "total": total,
        "groups": [{"matches": [{"match": match} for match in group]} for group in groups],
    }


def moneyline_draw(match_id):
    return {
        "label": " Draw ",
        "market_id": 1000 + match_id,
        "market_type": "polymarket",
        "condition_id": f"condition-{match_id}",
        "position_id": f"position-{match_id}",
        "outcome_index": 0,
        "is_negrisk": True,
    }


def draw_event(draw):
    end = datetime.now(timezone.utc) + timedelta(hours=1)
    return {"markets": [{
        "market": {
            "id": draw["market_id"],
            "market_type": "polymarket",
            "condition_id": draw["condition_id"],
            "sports_market_type": "moneyline",
            "market_end_date": end.isoformat(),
            "accepting_orders": True,
        },
        "options": [
            {"outcome_label": "Yes", "position_id": draw["position_id"]},
            {"outcome_label": "No", "position_id": f"{draw['position_id']}-no"},
        ],
    }]}


def match_detail(match, draw=None):
    return {
        "match": match,
        "market_sections": [{"blocks": [
            {"key": "game_lines.moneyline", "legs": [draw] if draw else []},
        ]}],
    }


def mock_preview(pages, details, event_markets, depth, requests):
    def serve(request):
        assert request.method == "GET"
        path, query = request.url.path, request.url.params
        requests.append((path, dict(query)))
        if path == "/api/v1/sport/matches":
            assert (query["sport"], query["group_by"], query["page_size"]) == ("soccer", "day", "20")
            return httpx.Response(200, json=pages[int(query["page"])])
        if path.startswith("/api/v1/sport/match/"):
            assert dict(query) == {key: str(value) for key, value in DETAIL_PARAMS.items()}
            match_id = int(path.rsplit("/", 1)[-1])
            return httpx.Response(200, json=details[match_id])
        if path.startswith("/api/v1/event/") and path.endswith("/markets"):
            event_id = int(path.split("/")[-2])
            return httpx.Response(200, json=event_markets[event_id])
        assert path == "/api/v1/orderbook/depth"
        assert query["source"] == "polymarket"
        token = query["position_id"]
        return httpx.Response(200, json={
            "position_id": token,
            "asks": [{"price": "0.50", "total_qty": depth[token]}],
        })

    return httpx.Client(base_url="https://preview.invalid", transport=httpx.MockTransport(serve))


@pytest.mark.parametrize("second_page_has_liquidity", [True, False])
def test_soccer_draw_scans_grouped_pages_and_checks_each_match_once(second_page_has_liquidity):
    without_draw, low_depth, later = (soccer_match(match_id) for match_id in (1, 2, 3))
    finished = [soccer_match(match_id, status="finished") for match_id in range(4, 22)]
    pages = {
        1: grouped_page(1, 22, [without_draw, *finished], [low_depth]),
        2: grouped_page(2, 22, [low_depth, later]),
    }
    first_draw, later_draw = moneyline_draw(2), moneyline_draw(3)
    details = {
        without_draw["id"]: match_detail(without_draw),
        low_depth["id"]: match_detail(low_depth, first_draw),
        later["id"]: match_detail(later, later_draw),
    }
    event_markets = {low_depth["event_id"]: draw_event(first_draw), later["event_id"]: draw_event(later_draw)}
    depth = {
        first_draw["position_id"]: "2",
        later_draw["position_id"]: "2.60" if second_page_has_liquidity else "2.59",
    }
    requests = []
    evidence = []

    def record(**fields):
        evidence.append(fields)

    with mock_preview(pages, details, event_markets, depth, requests) as client:
        if second_page_has_liquidity:
            selected, neg_risk = select_sports_draw(client, RUN, record, CONFIG)
            assert neg_risk is True
            assert selected["list_page"] == 2
            assert selected["match_id"] == later["id"]
            assert selected["event_id"] == later["event_id"]
            assert selected["market_id"] == str(later_draw["market_id"])
            assert selected["condition_id"] == later_draw["condition_id"]
            assert selected["position_id"] == later_draw["position_id"]
            assert selected["outcome"] == "DRAW"
            assert Decimal(selected["eligible_quote"]) == Decimal("1.3")
            assert {"stage": "market_selected", **selected} in evidence
        else:
            with pytest.raises(pytest.skip.Exception, match=r"足球列表.*1\.3 U"):
                select_sports_draw(client, RUN, record, CONFIG)
            assert not any(row["stage"] == "market_selected" for row in evidence)

    assert [query["page"] for path, query in requests if path == "/api/v1/sport/matches"] == ["1", "2"]
    detail_ids = [int(path.rsplit("/", 1)[-1]) for path, _ in requests if path.startswith("/api/v1/sport/match/")]
    assert sorted(detail_ids[:2]) == [1, 2]
    assert detail_ids[2:] == [3]
    assert [query["position_id"] for path, query in requests if path == "/api/v1/orderbook/depth"] == [
        first_draw["position_id"], later_draw["position_id"],
    ]


def test_soccer_draw_rejects_mismatched_event_id_before_checking_depth():
    listed = soccer_match(1)
    wrong_detail = match_detail({**listed, "event_id": 999}, moneyline_draw(1))
    requests = []

    with mock_preview({1: grouped_page(1, 1, [listed])}, {1: wrong_detail}, {}, {}, requests) as client:
        with pytest.raises(ValueError, match="比赛或事件 ID"):
            select_sports_draw(client, RUN, lambda **_: None, CONFIG)

    assert [path for path, _ in requests] == ["/api/v1/sport/matches", "/api/v1/sport/match/1"]
