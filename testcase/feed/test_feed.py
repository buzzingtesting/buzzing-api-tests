from datetime import datetime

import allure
import pytest

from function.feeds import get_feed_discovery, list_feeds, list_following_users
from function.identity import get_session_user_id
from function.reporting import PROJECT_NAME, ordered_suite_name
from function.response_checks import expect_native


pytestmark = [
    allure.parent_suite(PROJECT_NAME),
    allure.suite(ordered_suite_name("Feed")),
    allure.epic(PROJECT_NAME),
    allure.feature("Feed"),
]

TEXT = {"type": "string", "minLength": 1}
COUNT = {"type": "string", "pattern": "^[0-9]+$"}
DECIMAL = {"type": "string", "pattern": "^-?[0-9]+(?:\\.[0-9]+)?$"}
OBJECT = {"type": "object"}
FEED_ITEM = {
    "type": "object",
    "required": ["id", "kind", "author", "occurred_at", "source", "payload"],
    "properties": {
        "id": TEXT, "kind": TEXT, "author": OBJECT, "occurred_at": TEXT, "source": OBJECT, "payload": OBJECT,
    },
}
ANNOUNCEMENT = {
    "type": "object",
    "required": ["id", "title", "published_at", "pin"],
    "properties": {"id": TEXT, "title": TEXT, "published_at": TEXT, "pin": {"type": "boolean"}},
}
FEED_SCHEMA = {
    "type": "object",
    "required": ["items", "has_more", "graph_version", "announcements", "pinned_announcements"],
    "properties": {
        "items": {"type": "array", "items": FEED_ITEM},
        "has_more": {"type": "boolean"},
        "next_cursor": {"type": "string"},
        "graph_version": COUNT,
        "announcements": {"type": "array", "items": ANNOUNCEMENT},
        "pinned_announcements": {"type": "array", "items": ANNOUNCEMENT},
    },
}
FOLLOWING_PAGE_SCHEMA = {
    "type": "object",
    "required": ["user_id", "direction", "items", "has_more"],
    "properties": {
        "user_id": TEXT,
        "direction": {"const": "following"},
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["user_id", "is_following"],
                "properties": {"user_id": TEXT, "is_following": {"type": "boolean"}},
            },
        },
        "has_more": {"type": "boolean"},
        "next_cursor": {"type": "string"},
    },
}

AUTHOR = {"type": "object", "required": ["user_id"], "properties": {"user_id": TEXT}}
WINDOW = {
    "type": "object",
    "required": ["period", "window_start", "window_end", "timezone", "as_of"],
    "properties": {key: TEXT for key in ("period", "window_start", "window_end", "timezone", "as_of")},
}
DISCOVERY_ITEMS = {
    "top_trades": {"id": TEXT, "author": AUTHOR, "condition_id": TEXT, "position_id": TEXT, "pnl": DECIMAL},
    "top_volume": {"author": AUTHOR, "volume": DECIMAL},
    "hot_comments": {"id": TEXT, "event_id": TEXT, "author": AUTHOR, "body": {"type": "string"}, "like_count": COUNT},
}
DISCOVERY_SCHEMA = {
    "type": "object",
    "required": list(DISCOVERY_ITEMS),
    "properties": {
        key: {
            "type": "object",
            "required": ["window", "items"],
            "properties": {
                "window": WINDOW,
                "items": {
                    "type": "array",
                    "items": {"type": "object", "required": list(fields), "properties": fields},
                },
            },
        }
        for key, fields in DISCOVERY_ITEMS.items()
    },
}


@allure.title("Feed Global · 动态列表、游标与公告")
def test_global_feed(authenticated_api_client):
    params = {"scope": "FEED_SCOPE_GLOBAL", "limit": 20, "min_graph_version": 0}
    with allure.step("查询 Global Feed 并校验回包结构"):
        response = list_feeds(authenticated_api_client, params=params)
        result = expect_native(response, status=200, schema=FEED_SCHEMA)

    with allure.step("核对动态条数、游标和公告标记"):
        items = result["items"]
        assert len(items) <= params["limit"], "Feed 动态条数超过请求 limit"
        assert len({item["id"] for item in items}) == len(items), "Feed 同页存在重复动态 ID"
        assert int(result["graph_version"]) >= params["min_graph_version"], "Feed 图版本低于请求下限"
        assert not result["has_more"] or result.get("next_cursor", "").strip(), "有下一页时应返回游标"
        for announcement in result["pinned_announcements"]:
            assert announcement["pin"] is True, "置顶公告列表包含未标记为置顶的公告"
        payloads = {"FEED_KIND_TRADE": "trade", "FEED_KIND_POSITION_EXIT": "position_exit"}
        for item in items:
            key = payloads.get(item["kind"])
            if key:
                assert isinstance(item["payload"].get(key), dict), "Feed 动态类型与 payload 不一致"
        allure.attach(
            f"动态 {len(items)}，公告 {len(result['announcements'])}，置顶公告 {len(result['pinned_announcements'])}",
            name="Feed 返回统计",
        )


@allure.title("Feed Following · 首页评论作者均已关注")
def test_following_feed_comment_authors(authenticated_api_client):
    with allure.step("用当前会话查询 Following Feed 的首页评论"):
        viewer_id = get_session_user_id(authenticated_api_client)
        params = {"scope": "FEED_SCOPE_FOLLOWING", "limit": 20, "min_graph_version": 0}
        response = list_feeds(authenticated_api_client, params=params)
        result = expect_native(response, status=200, schema=FEED_SCHEMA)
        comments = [item for item in result["items"] if item["kind"] == "FEED_KIND_COMMENT"]
        if not comments:
            pytest.skip("Following Feed 首页没有评论，无法校验作者关注关系")
        author_ids = [item["author"].get("id") for item in comments]
        assert all(isinstance(author_id, str) and author_id.strip() for author_id in author_ids), "评论缺少作者 ID"

    with allure.step("逐页核对当前账号的关注名单和作者状态"):
        remaining = set(author_ids)
        query = {"limit": 50}
        seen_cursors = set()
        while remaining:
            response = list_following_users(authenticated_api_client, viewer_id, params=query)
            page = expect_native(response, status=200, schema=FOLLOWING_PAGE_SCHEMA)
            assert page["user_id"] == viewer_id, "关注名单归属与当前会话不一致"
            remaining.difference_update(user["user_id"] for user in page["items"] if user["is_following"])
            if not remaining or not page["has_more"]:
                break
            cursor = page.get("next_cursor", "")
            assert cursor.strip() and cursor not in seen_cursors, "关注名单分页游标缺失或重复"
            seen_cursors.add(cursor)
            query["cursor"] = cursor

        allure.attach(
            f"首页评论 {len(comments)} 条，作者 {len(set(author_ids))} 人，尚未确认已关注 {len(remaining)} 人",
            name="评论作者关注结果",
        )
        assert not remaining, "Following Feed 出现当前账号未关注的评论作者"


@allure.title("Feed Discovery · 桌面端热门成交、成交量和评论")
def test_feed_discovery(authenticated_api_client):
    with allure.step("查询桌面端 Discovery 并校验三个榜单"):
        response = get_feed_discovery(authenticated_api_client, mobile=False)
        result = expect_native(response, status=200, schema=DISCOVERY_SCHEMA)

    for key in DISCOVERY_ITEMS:
        with allure.step(f"校验 {key} 的统计窗口"):
            window = result[key]["window"]
            start, end, as_of = (datetime.fromisoformat(window[field])
                                 for field in ("window_start", "window_end", "as_of"))
            assert all(value.utcoffset() is not None for value in (start, end, as_of)), "榜单窗口时间缺少时区"
            assert start <= end, "榜单统计窗口起始时间晚于结束时间"
            allure.attach(str(len(result[key]["items"])), name=f"{key} 条数")
