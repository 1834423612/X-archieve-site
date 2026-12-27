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
        "denied",
        "restricted",
        "unauthorized",
        "forbidden",
        "rate",
        "rate_limited",
        "suspended",
        "blocked",
        "session",
        "mismatch",
        "profile_mismatch",
        "timeline_owner_mismatch",
    }
)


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
    if retry_after or reason in _REFUSALS:
        return False
    if status == 404:
        return not private or reason == "route_not_found"
    return status is None or status in (408, 425) or (type(status) is int and 500 <= status < 600)
