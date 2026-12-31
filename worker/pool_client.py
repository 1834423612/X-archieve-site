"""Public pool reads with opaque, account- and route-bound pagination tickets."""

import json
import os
import re
import stat
from contextlib import ExitStack
from dataclasses import dataclass, field

import urllib3

from . import source_registry
from .database import ROOT
from .media import UpstreamError
from .source_policy import access_refused

ORIGIN = source_registry.POOL_ORIGIN
_PROFILE = r"/2/profile/(?:[A-Za-z0-9_]{1,15}|id:[1-9][0-9]{0,31})"
_POST = r"/2/(conversation|status)/[1-9][0-9]{0,31}"
_REFUSED = {
    "deleted",
    "unavailable",
    "rate_limited",
    "rate_limit",
    "rate_limit_exceeded",
}


def articles_enabled():
    return source_registry.source("pool").permits("articles")


def listing_allowed(route):
    return route in ("replies", "statuses", "media", "articles") and source_registry.source("pool").permits(route)


def request_rpm():
    # The Worker additionally charges every internal upstream lookup.
    return source_registry.source("pool").limits()[1]


def valid_ticket(value):
    return (
        isinstance(value, str)
        and re.fullmatch(r"p1\.[A-Za-z0-9_-]{48,6000}", value) is not None
    )


@dataclass(frozen=True)
class PoolPage:
    uid: str
    route: str
    ticket: str = field(repr=False)

    def matches(self, path, params):
        if not isinstance(self.uid, str) or not valid_ticket(self.ticket):
            return False
        # Conversation tickets bind the focal post and ranking. They cannot
        # continue an account listing even if its numeric ID is identical.
        if self.route in ("likes", "recency"):
            return path == f"/2/conversation/{self.uid}" and params == {"ranking_mode": self.route}
        # Replies and originals share a path, but have distinct continuations.
        if not listing_allowed(self.route):
            return False
        listing = "statuses" if self.route == "replies" else self.route
        return (
            path == f"/2/profile/id:{self.uid}/{listing}"
            and params.get("with_replies")
            == ("true" if self.route == "replies" else None)
        )


def refused(data):
    """Do not treat an embedded refusal inside a gateway 5xx as an outage."""
    if not isinstance(data, dict):
        return False
    return (
        any(
            data.get(k) in (401, 402, 403, 429, 88, "401", "402", "403", "429", "88")
            for k in ("code", "status", "statusCode", "upstream_status")
        )
        or any(
            isinstance(data.get(k), str)
            and (access_refused(data[k]) or data[k].lower() in _REFUSED)
            for k in ("reason", "source_reason", "error")
        )
        or any(
            data.get(k) is True
            for k in ("protected", "login_required", "requires_login")
        )
    )


def focal_refusal(data):
    """Only the envelope, the subject and its own author describe focal access."""
    if refused(data):
        return True
    for key in ("status", "tweet", "profile", "user", "author"):
        subject = data.get(key)
        if isinstance(subject, dict) and (
            refused(subject) or refused(subject.get("author")) or refused(subject.get("user"))
        ):
            return True
    return False


def public_result(data):
    # A quote or thread may contain a protected author unrelated to the focal post.
    pending = [data]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            if refused(value):
                return False
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    return True


def available(exc, *, verify_missing=False):
    if getattr(exc, "retry_after", 0) or getattr(exc, "pool_blocked", False):
        return False
    if isinstance(exc, UpstreamError):
        return (verify_missing and exc.status == 404) or exc.status == 408 or 500 <= exc.status < 600
    return isinstance(exc, (OSError, urllib3.exceptions.HTTPError))


def _secret(directory, name):
    # Pin both directories via openat, and validate the actual opened file.
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(f.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_uid != os.geteuid()
            or info.st_nlink != 1
            or info.st_size > 4096
        ):
            raise ValueError("Unsafe service credential")
        return f.read(4097)


def enabled():
    """Scheduler check only. Never open a service credential while polling."""
    if not source_registry.source("pool").enabled:
        return False
    configured = os.getenv("FXEMBED_POOL_ORIGIN")
    if configured is not None:
        return configured == ORIGIN
    directory = ROOT / ".state" / "fx-pool"
    try:
        return (
            not directory.parent.is_symlink()
            and not directory.is_symlink()
            and stat.S_ISREG((directory / "enabled").lstat().st_mode)
        )
    except OSError:
        return False


def _headers():
    configured = os.getenv("FXEMBED_POOL_ORIGIN")
    if configured is not None and configured != ORIGIN:
        return None
    with ExitStack() as stack:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        state = os.open(ROOT / ".state", flags)
        stack.callback(os.close, state)
        directory = os.open("fx-pool", flags, dir_fd=state)
        stack.callback(os.close, directory)
        if configured is None and not stat.S_ISREG(
            os.stat("enabled", dir_fd=directory, follow_symlinks=False).st_mode
        ):
            return None
        token = _secret(directory, "service-token")
        if not re.fullmatch(rb"[a-f0-9]{64}\n?", token):
            return None
        headers = {"Authorization": "Bearer " + token.decode("ascii").rstrip("\n")}
        try:
            access = json.loads(_secret(directory, "access.json"))
        except FileNotFoundError:
            return headers
        if (
            not isinstance(access, dict)
            or set(access) != {"id", "secret"}
            or not isinstance(access["id"], str)
            or not isinstance(access["secret"], str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}\.access", access["id"])
            or not re.fullmatch(r"[!-~]{1,512}", access["secret"])
        ):
            return None
        headers["CF-Access-Client-Id"] = access["id"]
        headers["CF-Access-Client-Secret"] = access["secret"]
        return headers


def prepare(path, params):
    """Rebuild a small allowlisted query instead of forwarding anonymous options."""
    if (
        not source_registry.source("pool").permits(source_registry.operation(path, params))
        or params.get("cursor") is not None
        or "pool_page" in params
        or "poolPage" in params
    ):
        return None
    query = {}
    if re.fullmatch(r"/2/profile/id:[1-9][0-9]{0,25}/articles", path):
        if not articles_enabled() or "with_replies" in params:
            return None
        query["count"] = 20
    elif re.fullmatch(_PROFILE + r"/(statuses|media)", path):
        query["count"] = 20
        if path.endswith("/statuses") and params.get("with_replies") == "true":
            query["with_replies"] = "true"
    elif match := re.fullmatch(_POST, path):
        if match[1] == "conversation":
            if params.get("ranking_mode") not in ("likes", "recency"):
                return None
            query["ranking_mode"] = params["ranking_mode"]
    elif not re.fullmatch(_PROFILE, path):
        return None
    try:
        headers = _headers()
    except (OSError, ValueError, RecursionError):
        return None
    return (ORIGIN + path, query, headers) if headers else None
