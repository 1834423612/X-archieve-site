"""Bound failures shared by distinct accounts without spending waiting jobs' attempts."""

from contextlib import contextmanager
from contextvars import ContextVar

import urllib3

from . import provider_limit, source_manager
from .database import connect
from .media import UpstreamError

_enabled = ContextVar("monitor_public_timelines", default=False)
# Short, local circuit breaker. An explicit rate limit is separately enforced
# by provider_limit and may block these probes for much longer.
DELAYS = (60, 120, 180, 300)
_KEY = "source=%s AND route=%s AND pagination=%s"


class Cooling(Exception):
    def __init__(self, until):
        super().__init__("Timeline route cooling")
        self.until = until


@contextmanager
def monitor():
    token = _enabled.set(True)
    try:
        yield
    finally:
        _enabled.reset(token)


def _before(key):
    # Never hold a row lock across a network call. Lease just one probe
    # after a quiet period, with a short expiry if that worker is stopped.
    with connect() as db:
        row = db.execute(
            "SELECT retry_at, retry_at>clock_timestamp() AS cooling FROM timeline_health WHERE "
            + _KEY
            + " FOR UPDATE",
            key,
        ).fetchone()
        if not row:
            return False, None
        if row["cooling"]:
            raise Cooling(row["retry_at"])
        if row["retry_at"]:
            lease = db.execute(
                "UPDATE timeline_health SET probing=true,retry_at=clock_timestamp()+interval '90 seconds' WHERE "
                + _KEY
                + " RETURNING retry_at",
                key,
            ).fetchone()["retry_at"]
            return True, lease
        return True, None


def _failed(key, owner, exc, lease):
    if isinstance(exc, UpstreamError):
        code = f"http_{exc.status}"
    elif isinstance(exc, (TimeoutError, urllib3.exceptions.TimeoutError)):
        code = "timeout"
    else:
        code = "network"
    with connect() as db:
        db.execute(
            "INSERT INTO timeline_health(source,route,pagination) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
            key,
        )
        row = db.execute(
            "SELECT *, last_failure<clock_timestamp()-interval '10 minutes' AS stale "
            "FROM timeline_health WHERE " + _KEY + " FOR UPDATE",
            key,
        ).fetchone()
        if row["retry_at"] != lease:
            # Ignore an older request finishing after a newer probe began.
            return
        level = row["level"]
        owners = [] if not level and row["stale"] else row["owners"]
        # Keep three distinct recent failures, including failed recovery
        # probes. A permanently frozen first trio would favor the same failing
        # account on every subsequent cooldown expiry.
        owners = [prior for prior in owners if prior != owner][-2:] + [owner]
        if level or len(owners) >= 3:
            level = min(level + 1, len(DELAYS))
        delay = DELAYS[level - 1] if level else None
        db.execute(
            """UPDATE timeline_health SET owners=%s,level=%s,last_error_code=%s,probing=false,
                     last_failure=clock_timestamp(),retry_at=clock_timestamp()+make_interval(secs=>%s)
                     WHERE """
            + _KEY,
            (owners, level, code, delay, *key),
        )


@contextmanager
def watch(secondary, route, cursor, owner):
    # Named installations use per-node gates. Never probe, trip or reset
    # the default site's listing circuit on their behalf.
    if not _enabled.get() or (not secondary and source_manager.primary().peer):
        yield
        return
    key = ("mirror" if secondary else "official", route, bool(cursor))
    incident, lease = _before(key)
    try:
        yield
    except (UpstreamError, OSError, urllib3.exceptions.HTTPError, provider_limit.Waiting, ValueError) as exc:
        if isinstance(exc, (OSError, urllib3.exceptions.HTTPError)) or (
            isinstance(exc, UpstreamError) and not exc.retry_after
            and (exc.status == 408 or 500 <= exc.status < 600)
        ):
            _failed(key, owner, exc, lease)
        elif lease:
            # A global wait can prevent dispatch, and explicit denials or
            # invalid results cannot prove route health. Release only our own
            # probe lease without changing the provider's actual deadline.
            with connect() as db:
                db.execute(
                    "UPDATE timeline_health SET probing=false,retry_at=now() WHERE "
                    + _KEY
                    + " AND retry_at=%s",
                    (*key, lease),
                )
        raise
    else:
        if incident:
            with connect() as db:
                db.execute(
                    "DELETE FROM timeline_health WHERE "
                    + _KEY
                    + " AND retry_at IS NOT DISTINCT FROM %s",
                    (*key, lease),
                )
