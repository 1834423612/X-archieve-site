"""Read public posts from documented providers. Never sends a personal X session."""

import json
import math
import os
import re
import threading
import time
from collections import Counter
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import urlencode, urlsplit

import urllib3

from . import (
    polls,
    pool_client,
    pool_limits,
    provider_limit,
    queue_metrics,
    route_health,
    source_diagnostics,
    source_manager,
    source_registry,
)
from .cf_limits import daily_wait
from .evidence import is_recommendation, sanitize
from .fx_profile import biography
from .ingest import digest, handle, identifier, normalize
from .media import UpstreamError
from .quality import best_video, original_photo, original_profile
from .source_manager import SourceError
from .source_policy import access_refused, can_switch, status_routes, timeline_routes


def can_try_alternative(exc):
    """Only public, equivalent first-page requests can use another route."""
    if getattr(exc, "retry_after", 0):
        return False
    if isinstance(exc, UpstreamError):
        return can_switch(status=exc.status, retry_after=exc.retry_after)
    if isinstance(exc, SourceError):
        return exc.retryable and can_switch(status=None, reason=exc.code)
    return isinstance(exc, (OSError, urllib3.exceptions.HTTPError)) and can_switch(status=None)


def response_code(body):
    raw = body.get("code", 200)
    if not re.fullmatch(r"[1-5][0-9]{2}", str(raw)):
        raise SourceError("Invalid provider code", "invalid_response", retryable=True)
    return int(raw)


class PartialPage(SourceError):
    def __init__(self, items, failures, cursor=None, profile=None):
        super().__init__("Unparsed provider records")
        self.items = items
        self.failures = failures
        self.cursor = cursor
        self.profile = profile


@dataclass
class Conversation:
    ranking: str = "likes"
    endpoint: str | None = None
    reported: int | None = None
    replies: dict[str, str] = field(default_factory=dict)
    has_replies: bool = False
    previous: set[str] = field(default_factory=set)
    mirror: bool = False
    revisited: set[str] = field(default_factory=set)
    unavailable: list[dict] = field(default_factory=list)
    prefer_mirror: bool = False
    single_source: bool = False
    pool_supplement: bool = False
    saved_count: int = 0
    verify_missing: bool = False
    pool_missing: bool = False
    automatic: bool = False
    positive_count: bool = False
    pool_next: str | None = field(default=None, repr=False)
    pool_retry_at: int | None = None
    # Restricted to verified edges before persistence. Never export branch
    # capabilities in source records, cursor history or error messages.
    labels: dict[tuple[str, str], str] = field(default_factory=dict)
    branches: list[tuple[str, str, str]] = field(default_factory=list, repr=False)


PARSE_ERRORS = (ValueError, TypeError, KeyError, AttributeError, OverflowError, OSError)
_next_request = {}
_pace_lock = threading.Lock()
_host_locks = {}
_client = ContextVar("public_api_pool", default=None)
_pause_until = {}
_attempt = ContextVar("public_provider_attempt", default=None)
_pool_mode = ContextVar("public_pool_mode", default="optional")
_pool_recorder = ContextVar("public_pool_recorder", default=None)
_POOL_SPENT = object()
OFFICIAL = source_registry.OFFICIAL_ORIGIN


@contextmanager
def pool_primary():
    """Pin one job to the authenticated public-only service. No anonymous fallback."""
    token = _pool_mode.set("primary")
    try:
        yield
    except (UpstreamError, SourceError, OSError, urllib3.exceptions.HTTPError) as exc:
        exc.provider = provider_limit.POOL
        raise
    finally:
        _pool_mode.reset(token)


@contextmanager
def pool_already_tried():
    """This job already spent its independent pool attempt."""
    token = _pool_mode.set("skip")
    try:
        yield
    finally:
        _pool_mode.reset(token)


@contextmanager
def track_pool_attempts(callback):
    """Reserve at most one optional supplement and report its path to this job."""
    token = _pool_recorder.set(callback)
    try:
        yield
    finally:
        _pool_recorder.reset(token)


@contextmanager
def _public_origin(origin):
    """Carry quota and issuer through validation of a successful HTTP body."""
    attempt = provider_limit.Request(origin == OFFICIAL, pool=origin == pool_client.ORIGIN,
                                     node=source_registry.by_origin(origin))
    token = _attempt.set(attempt)
    ok = False
    try:
        yield attempt
        ok = True
    except (UpstreamError, SourceError, OSError, urllib3.exceptions.HTTPError) as exc:
        exc.provider = attempt.provider
        if getattr(attempt, "generic_forbidden", False):
            exc.generic_forbidden = True
        if attempt.pool_blocked or attempt.status in (401, 402, 403, 429):
            exc.pool_blocked = True
        if attempt.delay:
            exc.retry_after = attempt.delay
            exc.limit_recorded = attempt.durable
        raise
    finally:
        _attempt.reset(token)
        queue_metrics.finished(attempt, ok)


def secondary_origin(route=None, *, fallback=False):
    try:
        options = source_registry.mirrors(route, fallback=fallback)
    except source_registry.ConfigError:
        raise SourceError("Invalid secondary public origin", "profile_origin_invalid") from None
    return options[0].origin if options else None


def profile_mirror_origin():
    return secondary_origin("profile", fallback=True)


def public_interval(official):
    """A configured rate is a ceiling, never a target or a concurrency grant."""
    return source_registry.source("official" if official else "mirror").interval()


@contextmanager
def public_client():
    # Public queue only. No cookies, account sessions, uploads or media.
    with source_manager.http_client() as pool:
        token = _client.set(pool)
        try:
            yield
        finally:
            _client.reset(token)


def pace(endpoint):
    host = urlsplit(endpoint).hostname
    pool = endpoint.startswith(pool_client.ORIGIN + "/")
    official = endpoint.startswith(OFFICIAL + "/")
    node = source_manager.admitted(endpoint) or source_registry.by_origin("https://" + host)
    provider = (node.provider if node else provider_limit.POOL if pool else
                provider_limit.OFFICIAL if official else provider_limit.MIRROR)
    with _pace_lock:
        gate = _host_locks.setdefault(host, threading.Lock())
    # Wait for the host mutex and every moving budget on a single deadline.
    # A waiting fallback must not block the independent host.
    budget = source_manager.admission_remaining()
    expires = time.monotonic() + budget
    if not gate.acquire(timeout=budget):
        raise source_manager.Busy(provider)
    try:
        with _pace_lock:
            deadline = _next_request.get(host, 0)
        while True:
            now = time.monotonic()
            delay = deadline - now
            if delay > source_manager.ADMISSION_TIMEOUT and _client.get() is not None:
                # Long waits return an unsent queue lease without spending a retry.
                raise provider_limit.pacing_wait(delay, provider)
            if max(now, deadline) > expires:
                raise source_manager.Busy(provider)
            if delay > 0:
                time.sleep(delay)
            with _pace_lock:
                # A response on the other pool slot may lower the available
                # budget while we sleep. Recheck before starting this request.
                if _next_request.get(host, 0) > deadline:
                    deadline = _next_request[host]
                    continue
                interval = source_manager.interval(endpoint) or public_interval(official)
                now = time.monotonic()
                _next_request[host] = now + max(interval, provider_limit.recovery_interval(provider, now))
                return
    finally:
        gate.release()


def _observe_budget(endpoint, headers):
    interval = provider_limit.budget_interval(headers)
    if not interval:
        return
    host = urlsplit(endpoint).hostname
    with _pace_lock:
        _next_request[host] = max(_next_request.get(host, 0), time.monotonic() + interval)


def _access_reason(row):
    reason = row.get("reason")
    if reason in ("private", "protected"):
        return "protected"
    if reason in ("login_required", "authentication_required", "requires_login"):
        return "login_required"
    if reason:
        return None
    if row.get("protected") is True:
        return "protected"
    if row.get("login_required") is True or row.get("requires_login") is True:
        return "login_required"
    return None


def _access_error(kind, reason, uid):
    error = SourceError("Explicit access requirement", f"{kind}_{reason}")
    if isinstance(uid, str) and re.fullmatch(r"[1-9][0-9]{0,31}", uid):
        error.remote_uid = uid
    return error


def check_visibility(endpoint, data):
    """Interpret structured provider reasons only for the requested resource."""
    if not isinstance(data, dict) or is_recommendation(data) or str(data.get("code", 200)) not in (
        "200",
        "401",
        "403",
        "404",
        "410",
    ):
        return
    path = urlsplit(endpoint).path
    if match := re.fullmatch(r"/2/profile/([^/]+)(?:/statuses|/media|/articles)?", path):
        target = match[1]
        owner = data.get("profile") or data.get("user") or data
        if not isinstance(owner, dict) or is_recommendation(owner):
            return
        uid = owner.get("id", owner.get("user_id", data.get("id")))
        if uid is not None and data.get("id", uid) != uid:
            return
        reported_uid = uid
        if target.startswith("id:"):
            if uid is not None and uid != target[3:]:
                return
            uid = target[3:]
        elif str(owner.get("screen_name", target)).lower() != target.lower():
            return
        if data.get("reason") == "suspended" or owner.get("reason") == "suspended":
            if str(data.get("code")) in ("401", "403"):
                raise UpstreamError(int(data["code"]))
            # A timeline, an isolated handle lookup and a numeric echo can
            # never establish an account suspension on their own. Keep only
            # fields actually provided by the response, including on HTTP 4xx.
            report = _access_error("profile", "unconfirmed", reported_uid)
            report.reported_handle = owner.get("screen_name")
            report.envelope_handle = data.get("screen_name")
            report.retryable = path.endswith(("/statuses", "/media", "/articles")) and path.count("/") == 4
            raise report
        if any(
            entry.get("reason") in ("blocked", "deleted", "restricted") for entry in (data, owner)
        ):
            # Do not turn an explicit denial into an ordinary route miss or
            # use it as proof that a personal session would be sufficient.
            raise SourceError("Public profile access denied", "profile_restricted")
        access = _access_reason(data)
        if owner is not data and (target.startswith("id:") or owner.get("screen_name")):
            access = access or _access_reason(owner)
        if access:
            raise _access_error("profile", access, uid)
        return
    match = re.fullmatch(r"/(?:2/)?(?:conversation|status|thread)/(\d+)", path)
    if not match:
        return
    row = data.get("status") or data.get("tweet") or data
    if (
        not isinstance(row, dict)
        or is_recommendation(row)
        or any(str(entry.get("id", match[1])) != match[1] for entry in (data, row))
    ):
        return
    if row.get("type") != "tombstone" and row is not data:
        return
    reason = row.get("reason")
    if data.get("reason") in ("deleted", "restricted", "blocked", "suspended"):
        reason = data["reason"]
    if reason == "deleted":
        raise SourceError("Post deleted at source", "post_deleted")
    if reason in ("restricted", "blocked"):
        raise SourceError("Post restricted at source", "post_restricted")
    if reason == "suspended":
        raise SourceError("Post author suspended", "post_suspended")
    author = row.get("author") or {}
    if (
        isinstance(author, dict)
        and not is_recommendation(author)
        and (access := _access_reason(row))
    ):
        raise _access_error("post", access, author.get("id", row.get("author_id")))
    if reason == "unavailable" and row.get("type") == "tombstone":
        raise SourceError("Post unavailable at source", "post_unavailable")


def _check_conversation_access(endpoint, data):
    """Deny the current read without inferring a new private-session grant.

    A gateway can wrap an explicit denial in a transient error. A continuation
    may repeat the protected root instead of a reply list. Neither permits a
    retry, but unrelated quotes and replies say nothing about the root.
    """
    if not isinstance(data, dict) or is_recommendation(data):
        return
    path = urlsplit(endpoint).path
    match = re.fullmatch(r"/(?:2/)?(?:conversation|status|thread)/(\d+)", path)
    if not match or str(data.get("id", match[1])) != match[1]:
        return
    row = data.get("status") or data.get("tweet") or {}
    if not isinstance(row, dict) or is_recommendation(row) or str(row.get("id", match[1])) != match[1]:
        return
    author = row.get("author")
    if (
        any(access_refused(item.get("reason")) or _access_reason(item) for item in (data, row))
        or (row.get("id") == match[1] and isinstance(author, dict) and _access_reason(author))
    ):
        raise SourceError("Non-public conversation", "post_restricted")


def request_json(endpoint, params, headers):
    try:
        return source_manager.read_http(endpoint, params, headers, lambda: _dispatch(endpoint, params, headers))
    except source_manager.Busy as exc:
        # Local contention is not an upstream rate limit or a failed request.
        raise provider_limit.Waiting(datetime.now(UTC) + timedelta(seconds=1), exc.provider, shared=True) from None


def _dispatch(endpoint, params, headers):
    global _pause_until
    official = endpoint.startswith(OFFICIAL + "/")
    pool = endpoint.startswith(pool_client.ORIGIN + "/")
    if _pool_mode.get() == "primary" and not pool:
        raise SourceError("Unexpected pool request", "pool_scope")
    pace(endpoint)
    if endpoint.startswith(source_registry.PAID_ORIGIN + "/"):
        return _request_json(endpoint, params, headers)
    attempt = _attempt.get()
    node = source_manager.admitted(endpoint)
    if attempt is None or node and attempt.provider != node.provider:
        attempt = provider_limit.Request(official, pool=pool, node=node)
    if pool:
        attempt.route = pool_limits.route_for(endpoint, params)
    # Library callers outside the queue have no database transaction or lease.
    # Workers always recheck the durable deadline after host pacing instead.
    if not attempt.durable:
        # Keep a rejected target on hold even if a direct caller changes host.
        path = urlsplit(endpoint).path
        with _pace_lock:
            pauses = _pause_until or {}
            keys = (attempt.provider, path, *pool_limits.keys(attempt.route))
            until = max(pauses.get(key, 0) for key in keys)
            remaining = math.ceil(until - time.monotonic())
        if remaining > 0:
            exc = UpstreamError(429, remaining)
            exc.provider = attempt.provider
            exc.waiting = True
            raise exc
    try:
        with attempt:
            data = _request_json(endpoint, params, headers, attempt)
            attempt.body(data)
            return data
    finally:
        if not attempt.durable and attempt.delay:
            with _pace_lock:
                now = time.monotonic()
                _pause_until = {k: v for k, v in (_pause_until or {}).items() if v > now}
                for key in ((attempt.scope or attempt.provider,) if pool else (attempt.provider, path)):
                    _pause_until[key] = max(_pause_until.get(key, 0), now + attempt.delay)


def _request_json(endpoint, params, headers, attempt=None):
    def observe(data):
        if attempt and (response.status == 403 or (
            response.status == 200 and isinstance(data, dict) and str(data.get("code")) == "403"
        )):
            # Only an unexplained transport/envelope 403 is inconclusive.
            # Exclude structured denials, child refusals and budget signals.
            body = data if isinstance(data, dict) else {}
            evidence = {k: v for k, v in body.items() if k not in ("code", "status", "statusCode")
                        or str(v) != "403"}
            attempt.generic_forbidden = (
                not attempt.pool_blocked and not attempt.exhausted
                and not any(body.get(k) for k in ("reason", "source_reason", "error", "errors", "upstream_status"))
                and pool_client.public_result(evidence)
                and not re.search(r"protected|private|login|log in|unauthori[sz]ed|rate.?limit|restricted|blocked",
                                  str(body.get("message", "")), re.IGNORECASE)
            )
        if attempt and attempt.provider != provider_limit.POOL:
            if isinstance(data, dict):
                failed = response.status >= 400 or str(data.get("code", 200)) != "200"
                if failed and not pool_client.public_result(data):
                    attempt.pool_blocked = True
            source_diagnostics.observe(
                attempt.official, endpoint, params, response.status, response.headers,
                data, (source_manager.monotonic() - started) * 1000,
            )

    url = endpoint + "?" + urlencode({k: v for k, v in params.items() if v is not None})
    existing = _client.get() if attempt else None
    client = (
        nullcontext(existing)
        if existing
        else source_manager.http_client()
    )
    with client as pool:
        started = source_manager.monotonic()
        queue_metrics.dispatched(attempt, endpoint, params)
        with pool.request(
            "GET",
            url,
            headers=headers,
            preload_content=False,
            redirect=False,
            retries=False,
        ) as response:
            if attempt:
                attempt.headers(response.status, response.headers)
                if (
                    attempt.provider == provider_limit.POOL and response.status == 503
                    and not (attempt.delay or attempt.exhausted or attempt.pool_blocked)
                ):
                    wait = response.headers.get("X-Fx-Pool-Wait-Ms", "")
                    slot_busy = bool(re.fullmatch(r"[1-9][0-9]{0,5}", wait))
                    attempt.pool_wait = slot_busy or attempt.paced_until is not None
                    if slot_busy:
                        # A continuation must use its issuer. It can stay busy
                        # after the other slot has reopened for independent reads.
                        until = datetime.now(UTC) + timedelta(milliseconds=min(60000, max(1000, int(wait))))
                        if not attempt.paced_until or (params.get("pool_page") and until > attempt.paced_until):
                            raise provider_limit.Waiting(until, provider_limit.POOL)
                    if attempt.paced_until:
                        raise provider_limit.Waiting(attempt.paced_until, provider_limit.POOL, shared=True)
                if not attempt.delay:
                    _observe_budget(endpoint, response.headers)
            if response.status == 204:
                observe(None)
                return {"code": 204, "results": []}
            if response.status != 200:
                if attempt:
                    try:
                        raw_error = source_manager.read_body(response, 16384, started)
                    except (OSError, urllib3.exceptions.HTTPError) as exc:
                        # Do not turn a refusal or a rate limit into a retryable
                        # network miss if the explanation is cut off in transit.
                        raise UpstreamError(
                            response.status, provider_limit.retry_after(response.headers.get("Retry-After", ""))
                        ) from exc
                    try:
                        if response.status == 429 and raw_error.strip().lower() in (
                            b"", b"too many requests", b"rate limit exceeded"
                        ):
                            raise attempt.quota_error(attempt.reset_hint)
                        if wait := daily_wait(response.status, raw_error):
                            raise attempt.quota_error(wait)
                        reason = json.loads(raw_error)
                    except (TypeError, ValueError, RecursionError):
                        reason = None
                    observe(reason)
                    if isinstance(reason, dict):
                        attempt.body(reason)
                    if (
                        not attempt.delay
                        and attempt.provider != provider_limit.POOL
                        and response.status in (401, 403, 404, 410)
                        and not params.get("cursor")
                    ):
                        if response.status in (401, 403) and isinstance(reason, dict):
                            reason = {**reason, "code": response.status}
                        check_visibility(endpoint, reason)
                    if not attempt.delay and can_switch(status=response.status):
                        _check_conversation_access(endpoint, reason)
                raise UpstreamError(
                    response.status, provider_limit.retry_after(response.headers.get("Retry-After", ""))
                )
            limit = 16 * 1024 * 1024
            data = source_manager.read_body(response, limit + 1, started)
            if len(data) > limit:
                raise SourceError("Provider page exceeded limit")
            try:
                obj = json.loads(data)
            except (ValueError, RecursionError) as exc:
                observe(None)
                raise SourceError("Invalid provider JSON", "invalid_response", retryable=True) from exc
            observe(obj)
            if not isinstance(obj, dict):
                raise SourceError("Invalid provider page", "invalid_response", retryable=True)
            return obj


def _read_pool(path, params, *, page=None):
    if page is not None and (
        _pool_mode.get() != "primary"
        or not isinstance(page, pool_client.PoolPage)
        or not page.matches(path, params)
    ):
        raise SourceError("Incompatible pool continuation", "invalid_cursor")
    request = pool_client.prepare(path, params)
    if not request:
        raise SourceError("Pool configuration unavailable", "pool_unavailable")
    endpoint, query, headers = request
    if page is not None:
        query["pool_page"] = page.ticket
    recorder = _pool_recorder.get()
    if _pool_mode.get() == "optional" and callable(recorder):
        _pool_recorder.set(_POOL_SPENT)
        recorder(path)
    data = request_json(endpoint, query, headers)
    if not isinstance(data, dict):
        raise SourceError("Invalid pool response", "invalid_response", retryable=True)
    code = response_code(data)
    if code >= 400:
        if can_switch(status=code):
            _check_conversation_access(path, data)
        raise UpstreamError(code)
    if code != 200 or is_recommendation(data):
        raise SourceError("Invalid pool response", "invalid_response", retryable=True)
    if not pool_client.public_result(data):
        data = _minimize_context(data, path)
    if not pool_client.public_result(data):
        if _pool_mode.get() == "primary" and not page and pool_client.focal_refusal(data):
            check_visibility(path, data)
            # Only an exact subject can supply the identity for a later
            # user-confirmed lookup. Never accept one from a nested author.
            row = data.get("status")
            if (
                isinstance(row, dict) and not is_recommendation(row)
                and re.fullmatch(r"/2/(?:conversation|status)/[1-9][0-9]{0,31}", path)
                and row.get("id") == path.rsplit("/", 1)[1]
                and isinstance(author := row.get("author"), dict)
                and not is_recommendation(author)
                and (reason := _access_reason(row) or _access_reason(author))
            ):
                raise _access_error("post", reason, author.get("id"))
        # Never ingest a mixed page. A private quote, reply or unrelated
        # list entry does not establish the visibility of the focal subject.
        code = "pool_restricted" if pool_client.focal_refusal(data) else "pool_mixed"
        raise SourceError("Nonpublic pool response", code)
    conversation = path.startswith("/2/conversation/")
    if _pool_mode.get() != "primary" or not (conversation or path.endswith(("/statuses", "/media", "/articles"))):
        if conversation and data.get("poolPage") is not None:
            data = {**data, "has_next_page": True}
        data = {k: v for k, v in data.items() if k != "poolPage"}
    return data


def _pool_page(exc, path, params, *, verify_missing=False):
    """An optional public supplement can never replace the original failure."""
    if (
        _pool_mode.get() != "optional"
        or _pool_recorder.get() is _POOL_SPENT
        or not source_registry.anonymous(getattr(exc, "provider", None))
        or not pool_client.available(exc, verify_missing=verify_missing)
    ):
        return None
    try:
        with _public_origin(pool_client.ORIGIN):
            data = _read_pool(path, params)
        # Status reads inspect the original pagination metadata locally before
        # stripping it. An optional timeline can only ever supply a partial head.
        if path.startswith(("/2/conversation/", "/2/status/")):
            return data
        return {**data, "cursor": None, "partial": True}
    except (provider_limit.Waiting, UpstreamError, SourceError, OSError, urllib3.exceptions.HTTPError):
        return None


def iso_time(value):
    if value is None:
        return None
    if isinstance(value, (float, int)):
        return datetime.fromtimestamp(value, UTC).isoformat()
    try:
        return datetime.fromisoformat(value).isoformat()
    except ValueError:
        return parsedate_to_datetime(value).isoformat()


def attachments(row, paid):
    if paid:
        items = (row.get("extendedEntities") or {}).get("media", [])
    else:
        media = row.get("media") or {}
        items = media.get("all") or [*media.get("photos", []), *media.get("videos", [])]
    result = []
    for m in items:
        kind = m.get("type", "photo")
        if kind not in ("gif", "video", "animated_gif", "image", "photo"):
            continue
        video = kind in ("gif", "video", "animated_gif")
        url = best_video(m, paid) if video else original_photo(m.get("media_url_https") or m.get("url"))
        result.append(
            {
                "kind": "video" if video else "image",
                "url": url,
                "alt": m.get("altText") or m.get("alt_text"),
            }
        )
    return result


def reply_parent(row):
    parent = row.get("inReplyToId") or row.get("replying_to_status")
    if not parent and isinstance(row.get("replying_to"), dict):
        parent = row["replying_to"].get("status")
    return parent


def _notice(row):
    """Only interpret typed refusals on this row, never its text or quoted author."""
    if not isinstance(row, dict):
        return None
    for subject in (row, row.get("author")):
        if not isinstance(subject, dict):
            continue
        reason = subject.get("reason")
        if reason in ("deleted", "suspended"):
            return reason
        if _access_reason(subject) == "protected":
            return "protected"
        if pool_client.refused(subject):
            return "unavailable"
    if row.get("type") == "tombstone":
        reason = row.get("_notice")
        return reason if reason in ("deleted", "suspended", "protected") else "unavailable"
    return None


def _safe_context(row, *, reply=False, ancestors=()):
    if not isinstance(row, dict) or is_recommendation(row):
        return row
    if reply and (reason := _notice(row)):
        pid, parent = row.get("id"), reply_parent(row)
        if all(isinstance(x, str) and re.fullmatch("[1-9][0-9]{0,31}", x) for x in (pid, parent)) and pid != parent:
            return {"id": pid, "replying_to_status": parent, "type": "tombstone", "_notice": reason}
        return row
    # A repost can contain a quote of a quote. Keep only typed, separate
    # quote notices. Never turn a denied repost, ancestor or unknown field
    # into a public record. public_result checks the whole result again.
    if len(ancestors) >= 4:
        return row
    chain = (*ancestors, row.get("id"))
    for key in ("quote", "quoted_tweet", "retweeted_tweet", "reposted_status"):
        child = row.get(key)
        if not isinstance(child, dict):
            continue
        pid = child.get("id")
        if pid and pid in chain:
            continue
        if reason := _notice(child):
            if key not in ("quote", "quoted_tweet"):
                continue
            safe = {"type": "tombstone", "_notice": reason}
            if isinstance(pid, str) and re.fullmatch("[1-9][0-9]{0,31}", pid):
                safe["id"] = pid
        else:
            safe = _safe_context(child, ancestors=chain)
        if safe is not child:
            row = {**row, key: safe}
    return row


def _parent_notices(rows):
    """Accept only an explicit, unambiguous marker, never a missing result or generic refusal."""
    notices = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(pid := row.get("id"), str):
            continue
        reason = None
        if (row.get("type") == "tombstone" and row.get("provider", "twitter") == "twitter"
                and not row.get("promoted") and not is_recommendation(row)
                and not is_recommendation(row.get("author"))):
            reason = _notice(row)
        if notices.setdefault(pid, reason) != reason:
            notices[pid] = None
    return {pid: reason for pid, reason in notices.items() if reason}


def _minimize_context(data, path):
    """Keep the public subject, removing all payloads of identifiable denied children."""
    result = dict(data)
    for key in ("status", "tweet"):
        if key in data:
            result[key] = _safe_context(data[key])
    for key in ("replies", "thread", "results"):
        if isinstance(data.get(key), list):
            rows = []
            for row in data[key]:
                if key == "results" and isinstance(row, dict) and _notice(row):
                    # Only filter foreign timeline context, never a denied focal author.
                    author = row.get("author")
                    uid = author.get("id") if isinstance(author, dict) else None
                    if isinstance(uid, str) and re.fullmatch("[1-9][0-9]{0,31}", uid) and (
                        "/profile/id:" in path and f"/profile/id:{uid}/" not in path
                    ):
                        # Preserve only a typed ID and reason for a possible
                        # direct parent. It never becomes a public post.
                        if (row.get("type") == "tombstone" and _parent_notices([row])
                                and re.fullmatch(r"[1-9][0-9]{0,31}", row["id"])):
                            rows.append({"id": row["id"], "type": "tombstone", "_notice": _notice(row)})
                        continue
                rows.append(_safe_context(row, reply=key != "results"))
            result[key] = rows
    return result


def convert(row, paid, depth=0, *, include_context=True):
    if not isinstance(row, dict):
        raise SourceError("Invalid post record")
    if row.get("type") in (
        "tombstone",
        "user",
        "user_card",
        "profile",
        "module",
    ) or is_recommendation(row):
        return []
    author = row.get("author") or {}
    if is_recommendation(author) or is_recommendation(row.get("reposted_by")):
        return []
    a = {
        "id": identifier(author.get("id")),
        "handle": author.get("userName") or author.get("screen_name"),
        "name": author.get("name"),
        "bio": biography(author),
        "avatar": original_profile(author.get("avatar_url") or author.get("profilePicture")),
        "banner": original_profile(author.get("banner_url") or author.get("coverPicture")),
    }
    original = row.get("retweeted_tweet") or row.get("reposted_status")
    if include_context and isinstance(original, dict) and depth < 2:
        items = convert(original, paid, depth + 1)
        if items:
            if not depth:
                items[0].pop("_context", None)
            items[0].update(
                kind="repost",
                owner=a,
                _ownerProfile=sanitize(author),
                eventId=identifier(row["id"]),
                eventAt=iso_time(row.get("createdAt") or row.get("created_timestamp")),
            )
        return items
    note = row.get("note_tweet") or {}
    quote = row.get("quoted_tweet") or row.get("quote") or {}
    if is_recommendation(quote) or is_recommendation(quote.get("author")):
        quote = {}
    reply = reply_parent(row)
    item = {
        "id": identifier(row.get("id")),
        "author": a,
        "text": note.get("text") or row.get("text"),
        "createdAt": iso_time(
            row.get("created_timestamp") or row.get("createdAt") or row.get("created_at")
        ),
        "kind": "reply" if reply or row.get("isReply") else "original",
        "media": attachments(row, paid),
        "replyTo": reply,
        "quoteId": quote.get("id") or row.get("quotedStatusId"),
    }
    reposter = row.get("reposted_by")
    if isinstance(reposter, dict) and reposter.get("id"):
        item.update(
            kind="repost",
            owner={
                "id": identifier(reposter["id"]),
                "handle": reposter.get("screen_name"),
                "name": reposter.get("name"),
                "avatar": original_profile(reposter.get("avatar_url")),
            },
            eventAt=None,
        )
    article = row.get("article")
    if isinstance(article, dict):
        content = article.get("content")
        if isinstance(content, dict):
            blocks = content.get("blocks", [])
            item["article"] = (
                "\n".join(
                    b["text"] for b in blocks if isinstance(b, dict) and isinstance(b.get("text"), str)
                )
                or None
            )
        elif isinstance(content, str):
            item["article"] = content
    if poll := polls.normalize(row.get("poll"), row.get("card")):
        item["poll"] = poll
    item["_evidence"] = sanitize(row)
    if (
        not paid
        and quote.get("type") == "tombstone"
        and quote.get("id")
        and quote.get("provider", "twitter") == "twitter"
        and isinstance(quote.get("reason") or quote.get("_notice"), str)
    ):
        item["_quoteReason"] = quote.get("reason") or quote["_notice"]
    children = (
        convert(quote, paid, depth + 1)
        if include_context and depth < 2 and quote.get("id") and quote.get("author") and quote.get("type") != "tombstone"
        else []
    )
    if depth:
        item["_context"] = True
    return [item, *children]


def _read_profile(origin, name, expected=None, *, by_handle=False):
    path = "/2/profile/" + ("id:" + identifier(expected) if expected and not by_handle else name)
    # FxEmbed returns the same optional object as /about in this response.
    body = request_json(origin + path, {"about_account": "1"}, {})
    return _parse_profile(body, path, name, expected)


def refresh_profile(name, uid):
    """Refresh by the bound numeric ID, using the admitted public adapter."""
    if _pool_mode.get() == "primary":
        path = "/2/profile/id:" + identifier(uid)
        with _public_origin(pool_client.ORIGIN):
            return _parse_profile(_read_pool(path, {}), path, handle(name), uid)
    with _public_origin(source_manager.primary().origin):
        return _read_profile(source_manager.primary().origin, handle(name), identifier(uid) if uid is not None else None)


def check_bound_profile(name, uid):
    """Recheck a known owner without treating a missing timeline as a suspension."""
    handle(name)
    identifier(uid)
    # Both FxEmbed profile routes may omit screen_name when suspended. Only
    # IDs supplied by the two responses count, never a requested or hinted ID.
    for by_handle in (False, True):
        try:
            with _public_origin(source_manager.primary().origin):
                return _read_profile(source_manager.primary().origin, name, uid, by_handle=by_handle)
        except SourceError as exc:
            if exc.code != "profile_unconfirmed" or getattr(exc, "retry_after", 0):
                raise
            reported = getattr(exc, "remote_uid", None)
            if (reported and reported != uid) or any(
                value is not None and str(value).lower() != name.lower()
                for value in (getattr(exc, "reported_handle", None), getattr(exc, "envelope_handle", None))
            ):
                raise SourceError("Conflicting profile evidence", "profile_mismatch") from exc
            if not reported:
                if not by_handle:
                    raise
                raise SourceError("Unverified account suspension", "profile_suspected") from exc
            if by_handle:
                verified = _access_error("profile", "suspended", uid)
                verified.verified_handle = name.lower()
                raise verified from exc
        except UpstreamError as exc:
            if not by_handle or exc.status != 404 or exc.retry_after:
                raise
            raise SourceError("Unverified account suspension", "profile_suspected") from exc


def _parse_profile(body, path, name, expected=None):
    if expected:
        owner = body.get("profile") or body.get("user") or body
        if (
            not isinstance(owner, dict)
            or owner.get("id", expected) != expected
            or str(owner.get("screen_name", name)).lower() != name.lower()
        ):
            raise SourceError("Conflicting numeric profile", "profile_mismatch")
    check_visibility(path, body)
    code = response_code(body)
    if code == 204:
        raise SourceError("Empty public profile", "invalid_response", retryable=True)
    if code != 200:
        raise UpstreamError(code)
    profile = body.get("profile") or body.get("user")
    if not isinstance(profile, dict) or not profile:
        raise SourceError("Missing public profile", "invalid_response", retryable=True)
    if is_recommendation(profile) or str(profile.get("screen_name", "")).lower() != name.lower():
        raise SourceError("Profile owner mismatched", "profile_mismatch")
    try:
        identifier(profile.get("id"))
    except ValueError as exc:
        raise SourceError("Invalid profile owner ID", "profile_mismatch") from exc
    if expected and profile["id"] != expected:
        raise SourceError("Unexpected account ID", "profile_mismatch")
    if profile.get("protected") is True or is_recommendation(body):
        raise SourceError("Conflicting profile evidence", "profile_mismatch")
    return {
        **profile,
        **{
            key: original_profile(profile[key])
            for key in ("avatar_url", "banner_url")
            if isinstance(profile.get(key), str)
        },
    }


def _verify_suspension(name, uid, *, reported=False):
    # Anonymous handle responses sometimes label an active account suspended.
    # A numeric lookup must confirm the same UID and handle before binding.
    if not uid:
        raise SourceError("Unconfirmed account status", "profile_unconfirmed")
    try:
        with _public_origin(source_manager.primary().origin):
            return _read_profile(source_manager.primary().origin, name, uid)
    except SourceError as exc:
        if exc.code != "profile_unconfirmed":
            raise
        observed = getattr(exc, "reported_handle", None)
        if observed and str(observed).lower() != name.lower():
            raise SourceError("Conflicting numeric profile", "profile_mismatch") from exc
        # Only a current handle report AND a matching numeric profile with
        # an explicit owner can issue a suspension. A prior UID is a hint only.
        if reported and observed and getattr(exc, "remote_uid", None) == uid:
            verified = _access_error("profile", "suspended", uid)
            verified.verified_handle = name.lower()
            raise verified from exc
        raise
    except UpstreamError as exc:
        if exc.status not in (404, 410) or exc.retry_after:
            raise
        raise SourceError("Sources did not agree on account status", "profile_unconfirmed") from exc


def public_profile(name, *, secondary_only=False, official_only=False, prior_uid=None):
    """A mirror is operator-configured, never supplied by a crawl request."""
    handle(name)
    if _pool_mode.get() == "primary":
        with _public_origin(pool_client.ORIGIN):
            path = "/2/profile/" + name
            return _parse_profile(_read_pool(path, {}), path, name, prior_uid)
    primary = source_manager.primary().origin
    mirror = profile_mirror_origin()
    origins = [primary]
    if mirror and mirror != primary and not official_only:
        if mirror == pool_client.ORIGIN or not re.fullmatch(r"https://[a-z0-9-]+(?:\.[a-z0-9-]+)+", mirror):
            raise SourceError("Invalid configured profile origin", "profile_origin_invalid")
        origins.append(mirror)
    if secondary_only:
        origins = [secondary_origin("profile")]
        if not origins[0]:
            raise SourceError("Secondary disabled", "profile_origin_invalid")
    primary_failure = None
    for origin in origins:
        try:
            with _public_origin(origin):
                return _read_profile(origin, name)
        except provider_limit.Waiting:
            if primary_failure:
                raise primary_failure from None
            raise
        except (UpstreamError, SourceError, OSError, urllib3.exceptions.HTTPError) as exc:
            if primary_failure and getattr(exc, "waiting", False):
                raise primary_failure from None
            if getattr(exc, "retry_after", 0):
                raise
            if (
                not official_only and origin == origins[-1] and can_try_alternative(exc)
                and not getattr(exc, "pool_blocked", False)
                and not getattr(primary_failure, "pool_blocked", False)
                and getattr(primary_failure, "code", None) != "profile_unconfirmed"
            ):
                path = "/2/profile/" + name
                candidate = exc if pool_client.available(exc) else primary_failure
                supplement = _pool_page(candidate, path, {})
                if supplement:
                    try:
                        return _parse_profile(supplement, path, name, prior_uid)
                    except PARSE_ERRORS:
                        queue_metrics.reject_supplement()
                        raise exc from None
            if isinstance(exc, SourceError) and exc.code == "profile_unconfirmed":
                # A mirror-only worker must not bypass the official lane.
                if secondary_only:
                    raise
                observed = getattr(exc, "remote_uid", None)
                if observed and prior_uid and observed != prior_uid:
                    raise SourceError("Conflicting profile IDs", "profile_mismatch") from exc
                if not (observed or prior_uid) and origin != origins[-1]:
                    primary_failure = exc
                    continue
                return _verify_suspension(name, observed or prior_uid, reported=bool(observed))
            if (
                prior_uid
                and origin == primary
                and isinstance(exc, UpstreamError)
                and exc.status == 404
                and not exc.retry_after
            ):
                return _verify_suspension(name, prior_uid)
            if (
                primary_failure
                and isinstance(exc, UpstreamError)
                and exc.status == 404
                and not exc.retry_after
            ):
                raise primary_failure from None
            if origin == origins[-1] or not can_try_alternative(exc):
                raise
            primary_failure = exc
            continue


def resolve_account(source, name):
    handle(name)
    if source == "fxembed":
        profile = public_profile(name)
    else:
        key = os.getenv("TWITTERAPI_IO_KEY")
        if not key:
            raise SourceError("TwitterAPI.io key missing")
        body = request_json(
            source_registry.PAID_ORIGIN + "/twitter/user/info",
            {"userName": name},
            {"X-API-Key": key},
        )
        profile = body.get("data") or {}
    return identifier(profile.get("id"))


def single_public_status(target, *, secondary=False):
    """Read only the requested post and its quote, without conversation pagination."""
    identifier(target)
    origin = pool_client.ORIGIN if _pool_mode.get() == "primary" else source_manager.primary().origin
    if secondary:
        origin = secondary_origin("status")
        if not origin:
            raise SourceError("Secondary disabled", "profile_origin_invalid")
    with _public_origin(origin):
        path = "2/status/"
        if origin == pool_client.ORIGIN:
            data = _read_pool("/" + path + target, {})
            return _parse_status(data, origin, path, "status", target, {})[1]
        return _status_request(origin, path, "status", target, {})[1]


def _status_request(origin, path, key, target, params):
    data = request_json(origin + "/" + path + target, params, {})
    return _parse_status(data, origin, path, key, target, params)


def _parse_status(data, origin, path, key, target, params, *, pool_continuation=False):
    continuation = pool_continuation or bool(params.get("cursor"))
    if not continuation:
        check_visibility("/" + path + target, data)
    _check_conversation_access("/" + path + target, data)
    code = response_code(data)
    if code == 204:
        raise SourceError("Empty provider page", "status_unavailable", retryable=True)
    if code != 200:
        raise UpstreamError(code)
    row = data.get(key)
    if continuation and row is None and isinstance(data.get("replies"), list):
        # The original post was archived with the first page.
        return data, []
    if not isinstance(row, dict) or row.get("id") != target or is_recommendation(data):
        raise SourceError("Requested post unavailable", "status_unavailable", retryable=True)
    if (
        origin != OFFICIAL
        and isinstance(row.get("author"), dict)
        and row["author"].get("protected")
    ):
        raise SourceError("Unexpected protected result", "invalid_response")
    try:
        items = convert(_safe_context(row), False)
        for item in items:
            normalize(item)
    except PARSE_ERRORS as exc:
        raise SourceError("Invalid provider record", "invalid_response", retryable=True, issue="invalid_root") from exc
    if not items:
        raise SourceError("Requested post unavailable", "status_unavailable", retryable=True)
    root = items[0]
    if not ((root.get("text") or "").strip() or root.get("media") or root.get("article") or root.get("poll")):
        if not root.get("createdAt"):
            raise SourceError("Empty provider record", "status_unavailable", retryable=True)
        root["complete"] = False
    return data, items


def _pool_status(exc, path, key, target, params, *, verify_missing=False):
    data = _pool_page(exc, "/" + path + target, params, verify_missing=verify_missing)
    if data:
        try:
            return _parse_status(data, pool_client.ORIGIN, path, key, target, params)
        except PARSE_ERRORS:
            queue_metrics.reject_supplement()
            return None
    return None


def _pool_status_page(data, items, conversation, endpoint, *, page=None):
    """Do not infer an unseen page from a public reply counter."""
    # A verified continuation can contain replies without repeating the root.
    status = data.get("status") or {}
    root = items[0] if items else {}
    count = status.get("replies")
    if type(count) is int and 0 <= count < 2**63:
        conversation.reported = count
        conversation.positive_count = count > 0
    tokens = data.get("cursor")
    bottom = tokens.get("bottom") if isinstance(tokens, dict) else tokens
    more = data.get("has_next_page") is True or any(
        isinstance(token, str)
        and 0 < len(token) <= 8192
        and token.strip()
        and "\x00" not in token
        for token in (bottom, data.get("next_cursor"))
    )
    incomplete = (
        root.get("complete") is False
        or status.get("complete") is False
        or any(
            flag.get("partial") is True or flag.get("truncated") is True
            for flag in (status, data)
        )
        or any(not media.get("url") for media in root.get("media", []))
    )
    if incomplete and items:
        items[0]["complete"] = False
    ticket = data.get("poolPage")
    if ticket is not None and not pool_client.valid_ticket(ticket):
        raise SourceError("Invalid pool response ticket", "invalid_cursor", retryable=True)
    conversation.endpoint = endpoint
    conversation.mirror = False
    conversation.has_replies = endpoint == "fxembed-v2-conversation" and isinstance(
        data.get("replies"), list
    )
    # A page of already archived replies can still advance with a new
    # ticket. The identical ticket can only replay the current page.
    can_advance = (
        _pool_mode.get() == "primary" and conversation.has_replies
        and not incomplete and (page is None or ticket != page.ticket)
    )
    if conversation.has_replies and not incomplete and isinstance(data.get("replyBranches"), list):
        for branch in data["replyBranches"][:64]:
            if not isinstance(branch, dict) or not pool_client.valid_ticket(branch.get("poolPage")):
                continue
            key, kind, token = branch.get("id"), branch.get("kind"), branch["poolPage"]
            if (kind in ("more_replies", "more_threads", "probable_spam")
                    and isinstance(key, str) and re.fullmatch("[a-f0-9]{64}", key)
                    and token != ticket and (not page or token != page.ticket)):
                conversation.branches.append((key, kind, token))
    conversation.pool_next = ticket if can_advance else None
    conversation.pool_supplement = incomplete or ((more or ticket is not None) and not conversation.pool_next)
    # The queue keeps pool_next separately. Never export it as an anonymous cursor.
    return {
        k: v
        for k, v in data.items()
        if k not in ("cursor", "next_cursor", "has_next_page", "poolPage", "replyBranches")
    }, items


def _primary_conversation(target, cursor, conversation):
    if conversation.ranking not in ("likes", "recency"):
        raise SourceError("Unsupported pool ranking", "pool_scope")
    params = {"ranking_mode": conversation.ranking}
    data = _read_pool("/2/conversation/" + identifier(target), params, page=cursor)
    _, items = _parse_status(
        data, pool_client.ORIGIN, "2/conversation/", "status", target, params,
        pool_continuation=cursor is not None,
    )
    replies = data.get("replies")
    if replies is not None and (
        not isinstance(replies, list) or any(not isinstance(row, dict) for row in replies)
    ):
        raise SourceError("Invalid pool replies", "invalid_response", retryable=True, issue="invalid_replies")
    return _pool_status_page(data, items, conversation, "fxembed-v2-conversation", page=cursor)


def public_status(target, cursor, conversation):
    """Try equivalent public endpoints only on page one, under one request budget."""
    conversation.pool_next = conversation.pool_retry_at = None
    conversation.branches.clear()
    conversation.labels.clear()
    if _pool_mode.get() == "primary":
        with _public_origin(pool_client.ORIGIN) as read:
            page = _primary_conversation(target, cursor, conversation)
            if conversation.pool_next:
                conversation.pool_retry_at = read.page_retry_at
            return page
    if isinstance(cursor, pool_client.PoolPage) or pool_client.valid_ticket(cursor):
        raise SourceError("Unexpected pool ticket", "invalid_cursor")
    routes = status_routes()
    direct = source_manager.primary()
    primary = direct.origin
    mirror = secondary_origin("conversation")
    if cursor and conversation.mirror and not mirror:
        raise SourceError("Original origin disabled", "mirror_disabled")
    if cursor or conversation.ranking == "recency":
        routes = routes[:1]
    transient = failure = None
    pool_candidate = None
    # The queue authorizes exact public parents. Cursors and denials never transfer.
    verify_missing = conversation.verify_missing and cursor is None and not conversation.single_source
    pool_missing = conversation.pool_missing and cursor is None and not conversation.single_source
    remaining = 6  # Preserve the former three endpoint / two host ceiling.
    # Two missing results are enough for automatic reply repair. A failed
    # cursor, timeout or refusal is not a second observation of the post.
    missed = {}
    for index, (name, path, key) in enumerate(routes):
        origins = (primary, mirror) if mirror else (primary,)
        if cursor:
            origins = (mirror if conversation.mirror else primary,)
        elif pool_missing and index == 0:
            origins = (primary,)
        elif conversation.single_source:
            origins = (mirror if mirror and conversation.prefer_mirror else primary,)
        elif index == 0 and mirror and conversation.prefer_mirror:
            origins = (mirror, primary)
        params = (
            {"ranking_mode": conversation.ranking, "cursor": cursor} if name == routes[0][0] else {}
        )
        for origin in origins:
            operation = source_registry.operation("/" + path + target, params)
            if origin == primary and not direct.permits(operation):
                continue
            if origin == mirror and not source_registry.source("mirror").permits(operation):
                continue
            # Reserve one attempt per remaining family before repeating a
            # less informative route on the other host.
            if remaining <= len(routes) - index - 1:
                break
            remaining -= 1
            try:
                with _public_origin(origin):
                    data, items = _status_request(origin, path, key, target, params)
            except provider_limit.Waiting:
                if origin == primary or cursor or origin == origins[0]:
                    raise
                # A blocked optional mirror neither spent a call nor invalidated
                # the primary error. Keep trying the remaining official routes.
                mirror = None
                pool_candidate = None
                remaining += 1
                continue
            except (UpstreamError, SourceError, OSError, urllib3.exceptions.HTTPError) as exc:
                if origin != primary and origin != origins[0] and getattr(exc, "waiting", False):
                    mirror = None
                    pool_candidate = None
                    remaining += 1
                    continue
                if (conversation.automatic and not cursor and not transient
                        and not getattr(exc, "pool_blocked", False)
                        and not getattr(exc, "retry_after", 0)
                        and (getattr(exc, "status", None) in (404, 410)
                             or getattr(exc, "code", None) == "status_unavailable")):
                    missed[origin, path] = getattr(exc, "status", None) in (404, 410)
                    if len(missed) >= 2 or pool_missing:
                        exc.reply_checked = True
                        exc.confirmed_missing = all(missed.values())
                        raise
                if cursor or not can_try_alternative(exc):
                    # Do not let an anonymous mirror permanently mark a post
                    # deleted when the official service is down.
                    if (
                        origin != primary
                        and not getattr(exc, "retry_after", 0)
                        and isinstance(exc, SourceError)
                        and exc.code in ("post_deleted", "post_suspended", "post_unavailable")
                    ):
                        if transient:
                            raise transient from exc
                        unconfirmed = SourceError(
                            "Unconfirmed mirror result", "invalid_response", retryable=True
                        )
                        unconfirmed.provider = provider_limit.MIRROR
                        raise unconfirmed from exc
                    raise
                if pool_missing and index == 0 and getattr(exc, "status", None) == 404:
                    raise
                if (
                    verify_missing and index == 0 and getattr(exc, "status", None) == 404
                    and getattr(failure, "status", None) == 404
                    and not getattr(exc, "pool_blocked", False) and not getattr(failure, "pool_blocked", False)
                ):
                    # Both independent anonymous hosts agree. Preserve the
                    # official response regardless of the order of the reads.
                    if origin == primary:
                        raise
                    raise failure from None
                failure = exc
                if getattr(exc, "pool_blocked", False):
                    pool_candidate = False
                elif (
                    pool_candidate is None
                    and pool_client.available(exc, verify_missing=verify_missing and origin == primary)
                    and name in ("fxembed-v2-conversation", "fxembed-v2-status")
                ):
                    pool_candidate = (exc, name, path, key, params)
                if isinstance(exc, UpstreamError) and exc.status == 404:
                    # A missing conversation may still have a reply-bearing
                    # equivalent. A missing status can move to the next API.
                    if name != routes[0][0]:
                        break
                elif not isinstance(exc, SourceError) or exc.code != "status_unavailable":
                    transient = transient or exc
                continue
            if items:
                # Reply totals can include inaccessible or deleted posts. A
                # successful focal post ends failover even without a reply list.
                count = data[key].get("replies")
                if type(count) is int and 0 <= count < 2**63:
                    conversation.reported = count
                    conversation.positive_count = count > 0
            conversation.endpoint = name
            conversation.mirror = origin == mirror
            conversation.pool_supplement = False
            return data, items
        # A status-only fallback can silently lose all accessible replies.
        # Verify the same public conversation before downgrading the route.
        if (
            index == 0 and verify_missing and pool_candidate and remaining > 0
            and _pool_mode.get() == "optional" and _pool_recorder.get() is not _POOL_SPENT
            and pool_client.enabled()
        ):
            first = pool_candidate[0]
            try:
                with _public_origin(pool_client.ORIGIN):
                    return _primary_conversation(target, None, conversation)
            except UpstreamError as exc:
                if getattr(exc, "retry_after", 0) or getattr(exc, "pool_blocked", False):
                    raise
                if exc.status == 404:
                    if not transient and getattr(first, "status", None) == 404:
                        first.reply_checked = first.confirmed_missing = True
                    raise transient or first from exc
                raise
    if pool_candidate:
        exc, name, path, key, params = pool_candidate
        recovered = _pool_status(
            exc, path, key, target, params, verify_missing=verify_missing and remaining > 0
        )
        if recovered:
            data, items = recovered
            return _pool_status_page(data, items, conversation, name)
    raise transient or failure


def _reply_label(row):
    """Accept only explicit flags, never the post body, rank or engagement."""
    if any(row.get(k) is True for k in ("is_spam", "isSpam", "is_probable_spam", "isProbableSpam")):
        return "item"
    for key in ("reply_visibility", "replyVisibility", "spam_type", "spamType"):
        tag = row.get(key)
        if isinstance(tag, str) and tag.lower().replace("_", "") in (
            "spam", "probablespam", "possiblespam", "suspectedspam", "likelyspam", "potentialspam"
        ):
            return "prompt" if row.get("reply_visibility_source") == "prompt" else "item"
    return None


def conversation_rows(target, replies, thread, previous, *, revisited=None, labels=None):
    """Order only descendants of the focal post or a reply saved in this job.

    The two provider lists can be out of order, overlap, or contain other
    conversations. Keep each row with its own quote until the parent is known.
    """
    children = {}
    for index, row in enumerate([*replies, *(thread if isinstance(thread, list) else [])]):
        if not isinstance(row, dict) or is_recommendation(row):
            continue
        parent = reply_parent(row)
        if isinstance(parent, str):
            # Previously verified replies still demonstrate page progress on a
            # revisit. A separate, repeated author thread cannot do so.
            pid = row.get("id")
            if (
                revisited is not None
                and index < len(replies)
                and isinstance(pid, str)
                and pid in previous
                and (parent == target or parent in previous)
            ):
                revisited.add(pid)
            if (labels is not None and isinstance(pid, str) and not _notice(row)
                    and not any(row.get(k) for k in ("reposted_by", "reposted_status", "retweeted_tweet"))):
                evidence = _reply_label(row)
                if evidence and (pid, parent) not in labels:
                    labels[(pid, parent)] = evidence
            children.setdefault(parent, []).append(row)
    seen = {target, *previous}
    pending = list(seen)
    ordered = []
    while pending:
        for child in children.get(pending.pop(), ()):
            pid = child.get("id")
            if isinstance(pid, str):
                if pid in seen:
                    continue
                pending.append(pid)
                seen.add(pid)
            ordered.append(child)
    return ordered


def resolve_anchor(name, pid, pinned_id=None):
    """A numeric ID may be used only after the provider confirms the exact subject."""
    identifier(pid)
    data, items = public_status(pid, None, Conversation())
    row = data.get("status") or data.get("tweet") or {}
    author = row.get("author") or {}
    uid = identifier(author.get("id"))
    if (
        not items
        or items[0]["id"] != pid
        or items[0].get("kind") == "repost"
        or (author.get("screen_name") or "").lower() != name.lower()
        or author.get("protected")
        or (pinned_id and uid != pinned_id)
    ):
        raise SourceError("Anchor author mismatch", "anchor_mismatch")
    return uid, items


def anchored_page(uid, cursor, route, *, by_handle=None, expect_items=False, review=None, posts_first=False):
    """Each listing owns its cursor. Switch only on an unavailable first page."""
    candidates = tuple(r for r in ((route,) if route else timeline_routes()) if source_manager.primary().permits(r))
    if posts_first and not route and not cursor:
        # A different listing can fill an unavailable head, never a cursor.
        candidates = tuple(sorted(candidates, key=lambda name: name != "statuses"))
    target = by_handle or "id:" + uid
    # Only an unavailable preferred head merits an independent coverage
    # check. The fallback list can be richer than the selected content;
    # coverage_review applies the live policy before saving any of it.
    deferred = None
    attempted = None
    transient = None
    for variant in candidates:
        try:
            items, next_cursor = fetch_page("fxembed", "timeline", target, cursor, profile=variant)
            # Only a contradictory, terminal first page justifies another
            # listing. An empty page with a live cursor still belongs to it.
            if expect_items and not (items or cursor or next_cursor) and variant != candidates[-1]:
                empty = SourceError("Empty timeline despite prior posts", "invalid_response", retryable=True)
                empty.empty_head = True
                raise empty
        except route_health.Cooling as exc:
            if route or cursor:
                raise
            # This is a local circuit for a single listing, not a provider
            # or subject refusal. Use the same guarded one-head check as
            # for an actual transient error before degrading to media.
            if review and variant == candidates[0] and not by_handle:
                review.check(exc)
                if review.ticket:
                    return review.items, None, review.route
            if not deferred or exc.until < deferred.until:
                deferred = exc
            continue
        except (UpstreamError, SourceError, OSError, urllib3.exceptions.HTTPError) as exc:
            if route or cursor or not can_try_alternative(exc):
                raise
            if review and variant == candidates[0] and not by_handle:
                review.check(exc)
                if review.ticket:
                    return review.items, None, review.route
            attempted = exc
            if not isinstance(exc, UpstreamError) or exc.status != 404:
                transient = exc
            continue
        return items, next_cursor, variant
    # Only return the attempt to the queue if we actually skipped every call.
    # A miss on one listing says nothing about the ones we couldn't query.
    if review and review.items:
        # Also preserve a successful independent read if every remaining
        # listing was cooling. Never import its pagination ticket.
        review.supplement_only = True
        return [], None, "statuses"
    if attempted is not None:
        if deferred and transient is None:
            # Every actual call missed but another listing was skipped by
            # this reader's local circuit. Charge the 404 attempt here while
            # letting another reader check its own head during the backoff.
            raise SourceError("Incomplete timeline lookup", "route_cooling", retryable=True)
        raise transient or attempted
    if deferred:
        raise deferred
    raise SourceError("No public timeline")


@dataclass(frozen=True)
class MirrorPage:
    """A continuation issued by the same anonymous installation for this list."""
    issuer: str
    token: str

    def resolve(self, origin, target, profile):
        if (
            self.issuer != digest([origin, target, profile])
            or not isinstance(self.token, str)
            or pool_client.valid_ticket(self.token)
            or not 0 < len(self.token) <= 8192
            or "\x00" in self.token
        ):
            raise SourceError("Invalid supplement origin", "profile_origin_invalid")
        return self.token


def _pool_owned(row, target):
    # The flat API keeps the original author on a repost. In the nested
    # representation the outer author owns the event, as in convert().
    if not isinstance(row, dict) or is_recommendation(row):
        return False
    owner = row.get("author")
    if not isinstance(owner, dict) or is_recommendation(owner):
        return False
    nested = row.get("retweeted_tweet") or row.get("reposted_status")
    if not isinstance(nested, dict) and row.get("reposted_by") is not None:
        owner = row["reposted_by"]
        if not isinstance(owner, dict) or not owner.get("id") or is_recommendation(owner):
            return False
    if target.startswith("id:"):
        return owner.get("id") == target[3:]
    return str(owner.get("screen_name", "")).lower() == target.lower()


def _pool_rows(data, target):
    if not isinstance(data.get("results"), list):
        raise SourceError("Invalid pool timeline", "invalid_response", retryable=True)
    rows = [row for row in data["results"] if _pool_owned(row, target)]
    if data["results"] and not rows:
        raise SourceError("Pool timeline owner mismatched", "timeline_owner_mismatch")
    return rows


def _reply_context(results, owned):
    """Classify foreign context. Only a fully linked thread can establish coverage on its own."""
    # _pool_rows returns original references. A copied ID, recommendation or
    # malformed repost must not be mistaken for an ancestor of an owned reply.
    kept = {id(row) for row in owned}
    links, records = {}, {}
    copies = Counter()
    for row in results:
        if not isinstance(row, dict):
            return False
        pid = row.get("id")
        if not isinstance(pid, str) or not re.fullmatch(r"[1-9][0-9]{0,31}", pid):
            return False
        if pid in records:
            # The same parent can be attached to several different replies.
            # Conflicting versions, identities and extra copies are ambiguous.
            if records[pid] != row or (id(records[pid]) in kept) != (id(row) in kept):
                return False
            if id(row) not in kept:
                copies[pid] += 1
            continue
        records[pid] = row
        repost = any(row.get(key) is not None for key in ("reposted_by", "reposted_status", "retweeted_tweet"))
        if id(row) not in kept:
            author = row.get("author")
            if (repost or not isinstance(author, dict) or not isinstance(author.get("id"), str)
                    or not re.fullmatch(r"[1-9][0-9]{0,31}", author["id"])
                    or is_recommendation(row) or is_recommendation(author) or _notice(row)
                    or row.get("type") not in (None, "tweet", "status")):
                return False
        parent = None if repost else reply_parent(row)
        if parent is not None and not isinstance(parent, str):
            return False
        links[pid] = parent
    if copies:
        references = Counter(links.values())
        if any(references[pid] < count + 1 for pid, count in copies.items()):
            return False
    # Walk each ancestor only once. Never use a cycle as evidence.
    visited = set()
    for item in owned:
        current = item["id"]
        path = set()
        while current in links and current not in visited:
            if current in path:
                return False
            path.add(current)
            current = links[current]
        visited.update(path)
    if len(visited) == len(links):
        return "linked"
    # A separate, well-formed public row is not a verified parent. Only
    # an independently saved signature can vouch for that precise page.
    if not copies and all(not links[k] or links[k] not in links for k in links.keys() - visited):
        return "unlinked"
    return False


def review_pool_head(uid, route, listing):
    """The pool writer alone can take ownership of an optional read's ticket."""
    if _pool_mode.get() != "optional" or _pool_recorder.get() is _POOL_SPENT:
        return None
    recorder = _pool_recorder.get()
    if callable(recorder):
        _pool_recorder.set(_POOL_SPENT)
        recorder("/2/profile/id:" + uid + "/statuses")
    with pool_primary():
        return fetch_page("fxembed", "timeline", "id:" + uid, None, profile=route,
                          secondary=True, listing_info=listing)


def fetch_page(
    source, mode, target, cursor, window=None, *, conversation=None, profile="replies", secondary=False,
    listing_info=None,
):
    if mode == "status":
        identifier(target)
    elif mode == "timeline" and target.startswith("id:"):
        identifier(target[3:])
    else:
        handle(target)
    items = []
    primary_pool = _pool_mode.get() == "primary"
    pool_listing = primary_pool and mode == "timeline"
    if not primary_pool and (
        isinstance(cursor, pool_client.PoolPage) or pool_client.valid_ticket(cursor)
    ):
        raise SourceError("Unexpected pool ticket", "invalid_cursor")
    if primary_pool and (source != "fxembed" or mode not in ("timeline", "status")):
        raise SourceError("Unsupported pool request", "pool_scope")
    if source == "fxembed" and mode == "status":
        conversation = conversation or Conversation()
        data, items = public_status(target, cursor, conversation)
        if conversation.endpoint == "fxembed-v2-thread":
            # A thread can recover the author's own connected replies, not a
            # full comment list. Never consume foreign cursors or ancestors.
            uid = items[0]["author"]["id"]
            thread = data.get("thread")
            rows = conversation_rows(target, [], thread, set(), labels=conversation.labels)
            rows = [
                row for row in rows
                if isinstance(row.get("author"), dict) and row["author"].get("id") == uid
            ]
            next_cursor = None
        elif conversation.endpoint == "fxembed-v2-conversation" and (
            isinstance(data.get("replies"), list) or (not cursor and data.get("cursor"))
        ):
            conversation.has_replies = isinstance(data.get("replies"), list)
            rows = conversation_rows(
                target, data["replies"] if conversation.has_replies else [],
                data.get("thread"), conversation.previous,
                revisited=conversation.revisited, labels=conversation.labels,
            )
            tokens = data.get("cursor") or {}
            next_cursor = tokens.get("bottom") if isinstance(tokens, dict) else tokens
        else:
            if cursor:
                raise SourceError("Missing replies on continuation", "missing_replies", retryable=True)
            return items, None
    elif primary_pool:
        if not secondary or not target.startswith("id:") or not pool_client.listing_allowed(profile):
            raise SourceError("Unsupported pool listing", "pool_scope")
        route = "statuses" if profile == "replies" else profile
        params = {"with_replies": "true"} if profile == "replies" else {}
        with _public_origin(pool_client.ORIGIN) as read:
            data = _read_pool(f"/2/profile/{target}/{route}", params, page=cursor)
            rows = _pool_rows(data, target)
            next_cursor = data.get("poolPage")
            if listing_info is not None:
                # A legacy raw cursor, filtering or a partial response cannot
                # certify the end of an independently paged account.
                complete = not any(data.get(k) for k in ("partial", "cursor", "next_cursor", "has_next_page"))
                context = None
                if complete and profile == "replies" and len(rows) != len(data["results"]):
                    context = _reply_context(data["results"], rows)
                listing_info["verified"] = complete and (len(rows) == len(data["results"]) or context == "linked")
                if context == "unlinked":
                    listing_info["comparePage"] = True
            if next_cursor is not None and not pool_client.valid_ticket(next_cursor):
                raise SourceError("Invalid pool response ticket", "invalid_cursor", retryable=True)
            if listing_info is not None and next_cursor and read.page_retry_at:
                listing_info["retryAt"] = read.page_retry_at
    elif source == "fxembed":
        if mode == "window":
            raise SourceError("Date search needs the configured search provider")
        if profile not in (*timeline_routes(), "articles"):
            raise SourceError("Invalid public listing", "profile_origin_invalid")
        path = f"profile/{target}/" + ("statuses" if profile == "replies" else profile)
        origin = secondary_origin(profile) if secondary else source_manager.primary().origin
        if not origin or (secondary and cursor and not isinstance(cursor, MirrorPage)):
            raise SourceError("Incompatible timeline origin", "profile_origin_invalid")
        if isinstance(cursor, MirrorPage):
            if not secondary or profile not in ("media", "statuses"):
                raise SourceError("Incompatible supplement route", "profile_origin_invalid")
            cursor = cursor.resolve(origin, target, profile)
        params = {"count": 20, "cursor": cursor}
        if profile == "replies":
            params["with_replies"] = "true"
        if secondary and not cursor and profile in ("media", "statuses"):
            # Explicitly accept a filtered guest subset only as a first-page
            # supplement. Never ask the mirror to relay to the official API.
            params["partial"] = "1"
        try:
            with route_health.watch(secondary, profile, cursor, target), _public_origin(origin):
                data = request_json(origin + "/2/" + path, params, {})
                if not cursor:
                    check_visibility("/2/" + path, data)
                code = response_code(data)
                if code not in (200, 204):
                    raise UpstreamError(code)
                if data.get("partial") and (not secondary or cursor):
                    raise SourceError("Incomplete primary timeline", "invalid_response", retryable=True)
                rows = data.get("results", [] if code == 204 else None)
                if not isinstance(rows, list):
                    raise SourceError("Invalid timeline results", "invalid_response", retryable=True)
        except (UpstreamError, OSError, urllib3.exceptions.HTTPError) as exc:
            if not secondary or cursor:
                raise
            # Keep the mirror route failure visible, even if another provider
            # happens to return a usable first page.
            data = _pool_page(exc, "/2/" + path, params)
            if not data:
                raise
            try:
                rows = _pool_rows(data, target)
                pool_listing = True
            except SourceError:
                queue_metrics.reject_supplement()
                raise exc from None
            if not rows:
                raise
        if secondary and isinstance(rows, list):
            rows = [
                r for r in rows
                if isinstance(r, dict) and isinstance(r.get("author"), dict)
                and not r["author"].get("protected")
            ]
        tokens = {} if data.get("partial") else data.get("cursor") or {}
        next_cursor = tokens.get("bottom") if isinstance(tokens, dict) else tokens
    elif source == "twitterapi":
        key = os.getenv("TWITTERAPI_IO_KEY")
        if not key:
            raise SourceError("TwitterAPI.io key missing")
        if mode == "window":
            start, end = window
            params = {
                "query": f"from:{target} since_time:{start} until_time:{end}",
                "queryType": "Latest",
                "cursor": cursor,
            }
            endpoint = "tweet/advanced_search"
        elif mode == "status":
            params = {"tweet_ids": target}
            endpoint = "tweets"
        else:
            params = {"includeReplies": "true", "cursor": cursor}
            if target.startswith("id:"):
                params["userId"] = target[3:]
            else:
                params["userName"] = target
            endpoint = "user/last_tweets"
        data = request_json(source_registry.PAID_ORIGIN + "/twitter/" + endpoint, params, {"X-API-Key": key})
        if data.get("status") in ("error", "failed"):
            raise SourceError("Provider reported an error")
        payload = data.get("data", {}) if mode == "timeline" else data
        rows = payload.get("tweets")
        if mode == "timeline" and isinstance(rows, list) and payload.get("pin_tweet"):
            rows = [*rows, payload["pin_tweet"]]
        next_cursor = data.get("next_cursor") if data.get("has_next_page") else None
        if data.get("has_next_page") and not next_cursor:
            raise SourceError("Provider omitted next cursor")
    else:
        raise SourceError("Unknown provider")
    if not isinstance(rows, list) or (mode == "status" and not conversation and not rows):
        raise SourceError(
            "Missing provider result array", "invalid_response", retryable=source == "fxembed"
        )
    failures = []
    if next_cursor is not None and (
        not isinstance(next_cursor, str) or len(next_cursor) > 8192 or "\x00" in next_cursor
    ):
        if source != "fxembed":
            raise SourceError("Invalid provider cursor", "invalid_cursor")
        failures.append((digest("invalid_cursor"), None, None, "invalid_cursor"))
        next_cursor = None
    notices = (_parent_notices(data["results"])
               if source == "fxembed" and mode == "timeline" and profile == "replies"
               and isinstance(data.get("results"), list) else {})
    for row in rows:
        if is_recommendation(row):
            continue
        if mode == "status" and not conversation and isinstance(row, dict) and row.get("id") != target:
            continue
        if conversation:
            # Ignore descendants of a rejected or unparseable row on this page.
            parent = reply_parent(row)
            if (
                parent != target
                and parent not in conversation.previous
                and parent not in conversation.replies
            ):
                continue
            if row.get("reposted_by") or row.get("reposted_status") or row.get("retweeted_tweet"):
                continue
            if reason := _notice(row):
                pid = row.get("id")
                if (
                    isinstance(pid, str) and re.fullmatch("[1-9][0-9]{0,31}", pid)
                    and pid not in (target, parent) and pid not in conversation.replies
                ):
                    conversation.unavailable.append({
                        "id": pid, "replyTo": parent, "_unavailable": True, "_unavailableReason": reason,
                    })
                continue
        if source == "fxembed":
            row = _safe_context(row)
        try:
            # Search sometimes returns records just outside the requested window.
            # Filter the top-level event before expanding its quoted context.
            if mode == "window":
                if not isinstance(row, dict) or not row.get("createdAt"):
                    raise SourceError("Unknown search event time")
                stamp = datetime.fromisoformat(iso_time(row["createdAt"]))
                if stamp.tzinfo is None:
                    raise SourceError("Unknown search event timezone")
                if not window[0] <= stamp.timestamp() < window[1]:
                    continue
                owner = row.get("reposted_by") or row.get("author") or {}
                if (owner.get("userName") or owner.get("screen_name") or "").lower() != target.lower():
                    continue
            if pool_listing and profile == "articles":
                # A promoted post, repost or a headline without body is not
                # evidence of an article authored by this user. Do not ingest
                # quoted authors as standalone results on this route.
                if not isinstance(row.get("article"), dict) or any(
                    row.get(key) for key in ("reposted_by", "retweeted_tweet", "reposted_status")
                ):
                    continue
                parsed = convert(row, False, include_context=False)
                if not parsed or parsed[0]["kind"] != "original" or not (parsed[0].get("article") or "").strip():
                    continue
            else:
                parsed = convert(row, source == "twitterapi")
            for post in parsed:
                normalize(post)
            if (notices and parsed and parsed[0].get("kind") == "reply"
                    and (reason := notices.get(parsed[0].get("replyTo")))):
                parsed[0]["_parentNotice"] = reason
            if conversation and parsed:
                reply = parsed[0]
                if reply["id"] == target or reply["id"] in conversation.replies:
                    continue
                if not reply.get("replyTo") or reply["replyTo"] == reply["id"]:
                    raise SourceError("Missing reply parent")
                conversation.replies[reply["id"]] = reply["replyTo"]
            items.extend(parsed)
        except PARSE_ERRORS as exc:
            pid = row.get("id") if isinstance(row, dict) else None
            try:
                pid = identifier(pid)
            except ValueError:
                pid = None
            body = sanitize(row) if pid else None
            failures.append(
                (
                    digest(body if pid else (str(type(row)), len(failures))),
                    pid,
                    body,
                    type(exc).__name__,
                )
            )
    if failures:
        raise PartialPage(items, failures, next_cursor or None, profile)
    if pool_listing and profile == "articles" and listing_info is not None:
        # A missing body or a promoted post can be removed during conversion,
        # after the ownership check. Never certify such a page as empty.
        listing_info["verified"] = listing_info["verified"] and len(items) == len(data["results"])
    if (
        mode == "status"
        and not conversation
        and not any(
            not item.get("_context") and (item["id"] == target or item.get("eventId") == target)
            for item in items
        )
    ):
        raise SourceError("Requested post unavailable", "status_unavailable")
    return items, next_cursor or None
