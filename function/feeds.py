from function.api_client import request


def list_feeds(client, *, params):
    return request(client, "GET", "/api/v1/feeds", operation="feed_list", params=params)


def get_feed_discovery(client, *, mobile):
    return request(
        client, "GET", "/api/v1/feeds/discovery", operation="feed_discovery", params={"mobile": mobile},
    )


def list_following_users(client, user_id, *, params):
    return request(
        client, "GET", f"/api/v1/user/{user_id}/following", operation="following_users", params=params,
    )
