"""Public timeline request shapes only. Never store account identifiers or raw errors."""

import logging
import re
import threading
from collections import deque
from datetime import UTC, datetime
from urllib.parse import urlsplit

from . import provider_limit, source_registry


def buffer():
    return deque(maxlen=256)


_samples = buffer()
_lock = threading.Lock()
_log = logging.getLogger(__name__)
_REASONS = (
    "upstream_5xx", "upstream_http", "upstream_network", "upstream_non_json",
    "upstream_graphql", "upstream_shape", "empty_data", "guest_activation",
)
_METHODS = (
    "GuestActivate", "UserByScreenName", "UserResultByScreenName", "ProfileTimeline",
    "UserTweets", "ProfileWithRepliesTimeline", "UserTweetsAndReplies", "UserMedia",
)


def observe(official, endpoint, params, status, headers, data, elapsed_ms):
    path = urlsplit(endpoint).path
    match = re.fullmatch(r"/2/profile/([^/]+)/(statuses|media|articles)", path)
    if not match:
        return
    route = match[2]
    if route == "statuses" and params.get("with_replies") == "true":
        route = "replies"
    body = data if isinstance(data, dict) else {}
    code = str(body.get("code", ""))
    rows = body.get("results")
    cursor = body.get("cursor")
    cache = headers.get("CF-Cache-Status", "")
    alternate = body.get("source_route") if body.get("partial") is True else None
    reason = body.get("source_reason" if alternate else "reason")
    upstream = body.get("upstream_status")
    method = body.get("upstream_method")
    limited = provider_limit.header_delay(status, headers) is not None or provider_limit.limited_body(body)
    sample = {
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "source": (node.series if (node := source_registry.by_origin("https://" + urlsplit(endpoint).netloc))
                   else "official" if official else "mirror"),
        "route": route,
        "byId": match[1].startswith("id:"),
        "pagination": bool(params.get("cursor")),
        "allowPartial": str(params.get("partial")) == "1",
        "supplement": alternate if alternate in ("media", "replies", "statuses") else None,
        "reason": reason if reason in _REASONS else None,
        "upstreamStatus": upstream if type(upstream) is int and 400 <= upstream <= 599 else None,
        "upstreamMethod": method if method in _METHODS else None,
        "count": 20 if params.get("count") == 20 else None,
        "http": status,
        "code": int(code) if re.fullmatch("[1-5][0-9]{2}", code) else None,
        "results": len(rows) if isinstance(rows, list) else None,
        "hasNext": bool(cursor.get("bottom") if isinstance(cursor, dict) else cursor),
        "limitSignal": limited,
        "elapsedMs": max(0, int(elapsed_ms)),
        "cache": cache if cache in ("DYNAMIC", "HIT", "MISS", "BYPASS", "EXPIRED", "STALE") else None,
    }
    with _lock:
        _samples.appendleft(sample)
    if status >= 500 or (sample["code"] or 0) >= 500:
        _log.warning("FxEmbed timeline %s", sample)


def recent():
    with _lock:
        return list(_samples)[:80]
