from function.api_client import request


def list_notifications(client, *, params):
    return request(
        client, "GET", "/api/v1/notifications/list", operation="notification_list", params=params,
    )
