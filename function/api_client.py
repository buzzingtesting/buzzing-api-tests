import json
import logging
import time
from contextvars import ContextVar
from re import fullmatch

import httpx

from function.settings import BASE_URLS, get_environment


logger = logging.getLogger("buzzing.api")
LOGIN_PATH = "/api/v1/login"
ORDER_SUBMIT_PATH = "/api/v1/orderbook/orders/submit"
PREVIEW_SUBMIT_ALERT_REASONS = {
    "trade-service unavailable, request result unknown, do not replay": "订单结果未知，请回查原单",
    "Could not add funds. Please try again.": "Polymarket pUSD 补资未就绪",
}
preview_submit_error_handler = ContextVar("preview_submit_error_handler", default=None)
order_write_started = ContextVar("order_write_started", default=False)


class ApiTransportError(RuntimeError):
    """请求未收到 HTTP 响应。"""


def create_client(bearer_token=None):
    """创建匿名客户端，或注入由身份服务取得的 Bearer 凭证。"""
    environment = get_environment()
    base_url = httpx.URL(BASE_URLS[environment])

    def prepare_request(request):
        if request.url.scheme != "https" or request.url.netloc != base_url.netloc:
            raise ValueError("请求只能发送到当前环境的 HTTPS API")
        if environment == "prod" and request.method not in {"GET", "HEAD"}:
            if request.method != "POST" or request.url.raw_path != LOGIN_PATH.encode():
                raise ValueError("生产回归仅允许只读请求和 POST /api/v1/login")
        if bearer_token:
            request.headers["Authorization"] = f"Bearer {bearer_token}"

    return httpx.Client(
        base_url=base_url,
        timeout=8.0 if environment == "preview" else 10.0,
        follow_redirects=False,
        event_hooks={"request": [prepare_request]},
    )


def request(client, method, path, *, operation, **kwargs):
    """日志使用固定操作名，避免记录 URL 中的参数和用户标识。"""
    if method == "POST" and path in (ORDER_SUBMIT_PATH, "/api/v1/orderbook/order/cancel"):
        order_write_started.set(True)
    started = time.monotonic()
    try:
        response = client.request(method, path, **kwargs)
    except httpx.RequestError as error:
        failure = type(error).__name__
        logger.error("%s %s %s", method, operation, failure)
        raise ApiTransportError(f"{method} {operation} 请求失败（{failure}）") from None

    logger.info(
        "%s %s HTTP %s %.0fms",
        method,
        operation,
        response.status_code,
        (time.monotonic() - started) * 1000,
    )
    if method == "POST" and path == ORDER_SUBMIT_PATH and get_environment() == "preview":
        _report_preview_submit_error(response, operation, kwargs.get("json"))
    return response


def _submit_log_value(*values):
    for value in values:
        if type(value) is int or (isinstance(value, str) and fullmatch(r"[A-Za-z0-9_-]{1,128}", value)):
            return value
    return None


def _report_preview_submit_error(response, operation, payload):
    try:
        body = response.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    metadata = body.get("metadata") if isinstance(body.get("metadata"), dict) else {}
    result = body.get("data") if isinstance(body.get("data"), dict) else body
    legs = result.get("results")
    rejected_legs = [
        {"request_index": _submit_log_value(leg.get("request_index")),
         "error_code": _submit_log_value(leg.get("error_code"))}
        for leg in legs
        if isinstance(leg, dict) and leg.get("success") is False
    ] if isinstance(legs, list) else []
    if response.is_success and not rejected_legs:
        return

    headers = response.headers
    details = {
        "endpoint": ORDER_SUBMIT_PATH, "operation": operation, "http_status": response.status_code,
        "code": _submit_log_value(body.get("code")),
        "reason": _submit_log_value(body.get("reason")),
        "biz_code": _submit_log_value(metadata.get("biz_code"), body.get("biz_code")),
        "error_code": _submit_log_value(body.get("error_code"), metadata.get("error_code")),
        "request_id": _submit_log_value(headers.get("x-request-id"), metadata.get("request_id"),
                                        body.get("request_id"), body.get("requestId")),
        "trace_id": _submit_log_value(headers.get("x-trace-id"), headers.get("x-b3-traceid"),
                                      metadata.get("trace_id"), body.get("trace_id"), body.get("traceId")),
        "traceparent": _submit_log_value(headers.get("traceparent")),
        "cf_ray": _submit_log_value(headers.get("cf-ray")),
    }
    if isinstance(payload, dict):
        details["plan_id"] = _submit_log_value(payload.get("plan_id"))
    if rejected_legs:
        details["rejected_legs"] = rejected_legs

    message = body.get("message")
    if (response.status_code == 500 and body.get("code") == 500 and body.get("reason") == "INTERNAL"
            and metadata.get("biz_code") in ("1002", 1002)
            and isinstance(message, str) and message in PREVIEW_SUBMIT_ALERT_REASONS):
        details.update(message=message, alert_reason=PREVIEW_SUBMIT_ALERT_REASONS[message])

    logger.warning("Preview submit 错误 %s", json.dumps(details, ensure_ascii=False))
    if on_error := preview_submit_error_handler.get():
        on_error(details)
