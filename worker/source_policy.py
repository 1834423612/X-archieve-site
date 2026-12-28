"""Equivalent paths for a single archive request, within its existing grant."""

# Each family is ordered from the original route to its compatible alternatives.
# Article lists can supplement a timeline, never establish full coverage.
_FAMILIES = {
    "replies": ("replies", "profile_replies"),
    "statuses": ("statuses", "profile_statuses"),
    "media": ("media",),
    "articles": ("articles", "profile_articles"),
}
ROUTE_FAMILY = {route: family for family, routes in _FAMILIES.items() for route in routes}
_REFUSALS = frozenset(
    {
        "protected",
        "private",
        "login_required",
        "requires_login",
        "authentication_required",
        "post_protected",
        "post_restricted",
        "post_login_required",
        "profile_protected",
        "profile_restricted",
        "profile_login_required",
        "denied",
        "restricted",
        "unauthorized",
        "forbidden",
        "suspended",
        "blocked",
        "session",
        "mismatch",
        "profile_mismatch",
        "timeline_owner_mismatch",
    }
)


def access_refused(reason):
    """An explicit refusal wins over a generic retryable HTTP status."""
    return isinstance(reason, str) and reason.lower() in _REFUSALS


def rate_limited(reason):
    return isinstance(reason, str) and reason.lower() in ("rate", "rate_limited")


def private_retry_stop(*, failures=0, next_round=0):
    """A page failure and an exhausted set of equivalent routes have separate budgets."""
    if failures >= 5:
        return "同一页连续失败 5 次，已停止自动重试。保留已有进度，可手动继续。"
    if next_round > 3:
        return "已补查 3 轮，仍有内容无法核对。已停止自动重试，保留已有进度。"
    return None


def timeline_routes(private=False):
    if private:
        return tuple(ROUTE_FAMILY)
    return tuple(family for family in _FAMILIES if family != "articles")


def status_routes(private=False):
    if private:
        # Only the requested ID. A personal status grant excludes its conversation.
        return ("status", "by_id", "by_rest_ids", "by_ids")
    return (
        ("fxembed-v2-conversation", "2/conversation/", "status"),
        ("fxembed-v2-status", "2/status/", "status"),
        ("fxembed-v1-status", "status/", "tweet"),
        ("fxembed-v2-thread", "2/thread/", "status"),
    )


def can_switch(*, status, reason=None, retry_after=None, private=False):
    """The caller must separately verify scope, identity, cursor and request budget.

    None is a transport/validation failure already classified as retryable.
    A missing private object is *not* evidence of a missing operation.
    """
    if retry_after or access_refused(reason) or rate_limited(reason):
        return False
    if status == 404:
        return not private or reason == "route_not_found"
    return status is None or status in (408, 425) or (type(status) is int and 500 <= status < 600)
