from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from function import gmail_code, trade_preview
from function.trade_run import LIMIT_BUY, LIMIT_CANCEL, LIMIT_PARTIAL_CANCEL, POLYMARKET_BTC_BUY, TradeRun
from function.trade_state import BOOK


def make_run(scenario, funding="cash"):
    now = datetime.now(timezone.utc)
    return TradeRun(
        run_id="preview-precondition-test",
        account="ci_tester",
        funding=funding,
        batch_id="" if funding == "cash" else "1",
        start=now - timedelta(minutes=1),
        end=now + timedelta(minutes=1),
        scenario=scenario,
        price=Decimal("0.50"),
        selected_budget_raw=4_000_000 if scenario == LIMIT_PARTIAL_CANCEL else 0,
        select_from_volume=scenario in {LIMIT_BUY, LIMIT_CANCEL, LIMIT_PARTIAL_CANCEL},
    )


@pytest.mark.parametrize("timed_out_step", ["login", "select"])
def test_gmail_marks_only_the_imap_login_timeout(monkeypatch, timed_out_step):
    mailbox = Mock()
    getattr(mailbox, timed_out_step).side_effect = TimeoutError("mock timeout")
    monkeypatch.setattr(gmail_code, "_gmail_connection", lambda: nullcontext(mailbox))

    expected = gmail_code.GmailLoginTimeout if timed_out_step == "login" else TimeoutError
    with pytest.raises(expected) as error:
        with gmail_code.open_gmail("tester@example.invalid", "mock-password"):
            pytest.fail("timeout should stop mailbox setup")
    assert type(error.value) is expected
    if timed_out_step == "login":
        mailbox.select.assert_not_called()
    else:
        mailbox.select.assert_called_once_with("INBOX", readonly=True)


def fail_login(monkeypatch, error):
    monkeypatch.setenv("BUZZING_ENV", "preview")
    monkeypatch.setattr(trade_preview, "get_test_account", lambda _: ("ci_tester", {}))
    monkeypatch.setattr(trade_preview, "get_test_jwt", Mock(side_effect=error))
    no_client = Mock(side_effect=AssertionError("no trade API client may open after failed login"))
    monkeypatch.setattr(trade_preview, "create_client", no_client)
    return no_client


@pytest.mark.parametrize("scenario", [LIMIT_BUY, LIMIT_PARTIAL_CANCEL])
def test_own_limit_skips_after_typed_gmail_timeout_before_opening_trade_client(monkeypatch, scenario):
    no_client = fail_login(monkeypatch, gmail_code.GmailLoginTimeout("mock Gmail login timeout"))
    record = Mock()

    with pytest.raises(pytest.skip.Exception):
        trade_preview.execute_trade(make_run(scenario), record)
    no_client.assert_not_called()
    evidence = record.call_args.kwargs
    assert evidence["stage"] == "trade_precondition_skipped"
    assert evidence["phase"] == "登录"
    assert evidence["reason"]


@pytest.mark.parametrize(("scenario", "funding", "is_gmail"), [
    (LIMIT_BUY, "cash", False),
    (LIMIT_BUY, "credit", True),
    (POLYMARKET_BTC_BUY, "cash", True),
])
def test_other_auth_timeouts_keep_their_original_failure(monkeypatch, scenario, funding, is_gmail):
    error_type = gmail_code.GmailLoginTimeout if is_gmail else TimeoutError
    original = error_type("mock authentication failure")
    no_client = fail_login(monkeypatch, original)
    record = Mock()

    with pytest.raises(error_type) as raised:
        trade_preview.execute_trade(make_run(scenario, funding), record)
    assert raised.value is original
    no_client.assert_not_called()
    record.assert_not_called()


@pytest.mark.parametrize(("scenario", "venue", "plan_issue", "expected"), [
    (LIMIT_BUY, "buzzing", None, pytest.skip.Exception),
    (LIMIT_PARTIAL_CANCEL, "buzzing", None, pytest.skip.Exception),
    (LIMIT_BUY, "polymarket", None, ValueError),
    (LIMIT_PARTIAL_CANCEL, "buzzing", "invalid_id", ValueError),
    (LIMIT_BUY, "buzzing", "invalid_expiry", ValueError),
    (LIMIT_PARTIAL_CANCEL, "buzzing", "missing_expiry", (KeyError, ValueError)),
    (LIMIT_CANCEL, "buzzing", None, pytest.fail.Exception),
])
def test_preparation_only_skips_valid_own_active_cash_plan_needing_client_signer(scenario, venue, plan_issue, expected):
    run = make_run(scenario)
    market = {"condition_id": "mock-condition", "token_id": "123"}
    payload = trade_preview.prepare_payload(run, market, "mock-signer", "mock-maker")
    plan = {
        "venue": venue,
        "cash_signing": "client",
        "cash_leg": {"order_hash": "0x" + "a" * 64},
        "legs": [{
            "funding_source": "cash", "order_hash": "0x" + "a" * 64, "side": "BUY",
            "quantity": "2000000", "quote_amount": "1000000", "est_fee": "10000",
        }],
        "plan_id": "invalid" if plan_issue == "invalid_id" else "a" * 32,
        "logical_order_id": "764bce74-6aa0-453e-ad7c-08d66c3b2c08",
        "plan_expires_at": (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat(),
        "credit_applied": False,
    }
    if plan_issue == "invalid_expiry":
        plan["plan_expires_at"] = "invalid timestamp"
    elif plan_issue == "missing_expiry":
        del plan["plan_expires_at"]
    invoked = []
    record = Mock()

    def serve(request):
        invoked.append((request.method, request.url.path))
        assert invoked == [("POST", BOOK + "orders/prepare")], "only mocked prepare may be called"
        return httpx.Response(200, json=plan)

    with httpx.Client(base_url="https://preview.invalid", transport=httpx.MockTransport(serve)) as client:
        support = SimpleNamespace(cash=trade_preview.OrderbookApiResponses())
        api, _, _ = trade_preview.checked_api(client, run, support, record, market=market)
        with pytest.raises(expected):
            api("POST", BOOK + "orders/prepare", 200, token="mock-session", json=payload)

    assert invoked == [("POST", BOOK + "orders/prepare")]
    skips = [call.kwargs for call in record.call_args_list if call.kwargs["stage"] == "trade_precondition_skipped"]
    if expected is pytest.skip.Exception:
        assert len(skips) == 1
        assert skips[0]["phase"] == "prepare"
        assert skips[0]["plan_id"] == plan["plan_id"]
        assert skips[0]["logical_order_id"] == plan["logical_order_id"]
        assert skips[0]["reason"]
    else:
        assert not skips
