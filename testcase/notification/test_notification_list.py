from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from time import monotonic

import allure
import pytest

from function.notifications import list_notifications
from function.reporting import PROJECT_NAME, ordered_suite_name
from function.response_checks import expect_native


pytestmark = [
    allure.parent_suite(PROJECT_NAME),
    allure.suite(ordered_suite_name("通知")),
    allure.epic(PROJECT_NAME),
    allure.feature("通知"),
]

NONNEGATIVE_INTEGER = {"type": "integer", "minimum": 0}
NOTIFICATION_SCHEMA = {
    "type": "object",
    "required": ["id", "type", "status", "created_at"],
    "properties": {
        "id": {"type": "integer", "minimum": 1},
        "type": {"type": "string", "minLength": 1},
        "status": {"enum": ["unread", "read", "dismissed"]},
        "created_at": {"type": "string", "minLength": 1},
    },
}
RECENT_DURATION = timedelta(days=3)


@allure.title("通知列表 · {window} 时间窗口与分页")
@pytest.mark.parametrize("window", ["recent", "earlier"])
def test_notification_list_window(authenticated_api_client, window):
    params = {"page": 1, "page_size": 20, "window": window}
    with allure.step("查询当前账号的通知首页并校验回包结构"):
        started = monotonic()
        response = list_notifications(authenticated_api_client, params=params)
        # HTTP Date is second-granular; the request interval also allows for transit time.
        tolerance = timedelta(seconds=1 + monotonic() - started)
        result = expect_native(
            response,
            status=200,
            schema={
                "type": "object",
                "required": ["notifications", "total", "page", "page_size", "unread_count",
                             "recent_count", "earlier_count"],
                "properties": {
                    "notifications": {"type": "array", "items": NOTIFICATION_SCHEMA},
                    "total": NONNEGATIVE_INTEGER,
                    "page": {"const": params["page"]},
                    "page_size": {"const": params["page_size"]},
                    "unread_count": NONNEGATIVE_INTEGER,
                    "recent_count": NONNEGATIVE_INTEGER,
                    "earlier_count": NONNEGATIVE_INTEGER,
                },
            },
        )

    with allure.step("核对窗口总数、首页条数和通知 ID"):
        items = result["notifications"]
        assert result["total"] == result[f"{window}_count"], "通知总数与请求的时间窗口计数不一致"
        assert len(items) == min(params["page_size"], result["total"]), "通知首页条数与分页总数不一致"
        assert len({item["id"] for item in items}) == len(items), "通知首页包含重复 ID"

    with allure.step("核对创建时间倒序及滚动 72 小时边界"):
        created_times = [datetime.fromisoformat(item["created_at"]) for item in items]
        assert all(created.utcoffset() is not None for created in created_times), "通知创建时间缺少时区"
        assert created_times == sorted(created_times, reverse=True), "通知未按创建时间倒序"
        date_header = response.headers.get("date")
        server_time = parsedate_to_datetime(date_header) if date_header else datetime.now(timezone.utc)
        cutoff = server_time - RECENT_DURATION
        if window == "recent":
            assert all(created >= cutoff - tolerance for created in created_times), "recent 包含超过 72 小时的通知"
        else:
            assert all(created < cutoff + tolerance for created in created_times), "earlier 包含最近 72 小时内的通知"
        allure.attach(
            f"窗口 {window}，首页 {len(items)} 条，窗口总数 {result['total']}，未读 {result['unread_count']}",
            name="通知列表统计",
        )
