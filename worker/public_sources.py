"""Public reader admission shared by the scheduler, queue view and one-shot reads."""

from itertools import count

import urllib3
from psycopg import sql

from . import (
    database,
    handoff,
    mirror_progress,
    pool_client,
    pool_limits,
    pool_progress,
    pool_transfer,
    provider_limit,
    queue_metrics,
    route_health,
    sources,
)


def providers(route):
    readers = [provider_limit.OFFICIAL]
    if pool_client.enabled() and (
        route in ("profile", "status", "conversation")
        or pool_client.listing_allowed(route)
    ):
        readers.append(provider_limit.POOL)
    if sources.secondary_origin():
        readers.append(provider_limit.MIRROR)
    return readers


# Rotate only equivalent head reads. The scheduler already allocates work
# through concurrent leases, and each provider retains its own opaque cursors.
_turn = count()


def available(db, route):
    readers = providers(route)
    waits = db.execute(
        """SELECT CASE WHEN starts_with(provider,'fxembed_pool:') THEN 'fxembed_pool' ELSE provider END AS provider,
                  retry_at,false AS listing FROM provider_cooldowns
           WHERE provider=ANY(%s) AND retry_at>now()
           UNION ALL
           SELECT CASE source WHEN 'official' THEN 'fxembed' ELSE 'fxembed_mirror' END,
                  retry_at,true FROM timeline_health
           WHERE source IN ('official','mirror') AND route=%s AND NOT pagination AND retry_at>now()""",
        ([*readers, *pool_limits.keys(route)], route),
    ).fetchall()
    blocked = {}
    for row in waits:
        name = row["provider"]
        if name in readers and (
            name not in blocked or row["retry_at"] > blocked[name]["retry_at"]
        ):
            blocked[name] = row
    ready = [name for name in readers if name not in blocked]
    if ready:
        return ready
    first = min(blocked.values(), key=lambda row: row["retry_at"])
    if first["listing"]:
        raise route_health.Cooling(first["retry_at"])
    raise provider_limit.Waiting(first["retry_at"], first["provider"], shared=True)


def read_head(readers, read, *, subject=None):
    """Handle a late cooldown or a transport failure once per eligible public reader."""
    if not readers:
        return None
    start = next(_turn) % len(readers) if len(readers) > 1 else 0
    for index in range(len(readers)):
        provider = readers[(start + index) % len(readers)]
        try:
            with (
                sources.pool_primary()
                if provider == provider_limit.POOL
                else sources.pool_already_tried()
            ):
                return read(provider)
        except (route_health.Cooling, provider_limit.Waiting) as exc:
            if index + 1 == len(readers) or getattr(exc, "previous", None):
                raise
        except (
            sources.UpstreamError,
            sources.SourceError,
            OSError,
            urllib3.exceptions.HTTPError,
        ) as exc:
            quota = getattr(exc, "provider_only", False)
            if subject and getattr(exc, "limit_recorded", False) and not quota:
                # A preview can be immediately followed by the real submission.
                # Record the target deadline before either can use another reader.
                with database.connect() as db:
                    mirror_progress.hold(
                        db,
                        {"source": provider_limit.OFFICIAL, **subject},
                        getattr(exc, "provider", provider),
                    )
                raise
            if index + 1 == len(readers) or not (
                quota
                or pool_client.available(exc)
                or getattr(exc, "code", None) == "pool_unavailable"
            ):
                raise


def alternate(lane):
    """Return the same reader-specific candidate constraints for claims and inspection."""
    extra = (
        mirror_progress.AVAILABLE
        + sql.SQL(""" AND NOT jobs.payload ?| ARRAY['reviewParked','replyCheck']
            AND coalesce(jobs.last_error_code,'') NOT IN ('profile_suspected','profile_suspended')""")
    )
    if lane == "mirror" and pool_client.enabled():
        extra += pool_transfer.available()
    if lane == "pool":
        history = pool_progress.RECENT
        health_join, health_rank = pool_progress.JOINS, pool_progress.RANK
        due = sql.SQL("TRUE") + pool_progress.eligible()
        provider = sql.SQL("'fxembed_pool'")
    else:
        history = sql.SQL("")
        health_join, health_rank = mirror_progress.JOINS, mirror_progress.RANK
        due = sql.SQL("TRUE") + mirror_progress.ELIGIBLE
        if queue_metrics.defer_mirror_first_read():
            # Allow pinned pages, explicit reviews and outage handoffs.
            due += sql.SQL(""" AND (jobs.job_type<>'status' OR cp.cursor IS NOT NULL
                OR avail.blocked OR jobs.last_error_code='source_check')""")
        provider = sql.SQL("'fxembed_mirror'")
    return history, health_join, health_rank, due, provider, extra


def timer_turn(lane):
    """Bound the first look to one second. All admission and subject gates still apply.

    A second claimant can be waiting on the DB lock before timers commit.
    Put the hint on the new row, never on the process that happens to wake
    first. A new lease consumes it atomically, even on an interrupted read.
    """
    if lane == "pool":
        return sql.SQL(""" AND CASE WHEN jobs.payload->>'timerTurn'='official'
                AND NOT jobs.payload ? 'forceNext' AND jobs.created_at>clock_timestamp()-interval '1 second' THEN
            EXISTS (SELECT FROM provider_cooldowns WHERE provider='fxembed' AND retry_at>now())
            OR EXISTS (SELECT FROM timeline_health WHERE source='official' AND route=subject.route
                          AND NOT pagination AND retry_at>now()) ELSE true END""")
    return sql.SQL(""" AND CASE WHEN jobs.payload->>'timerTurn' IN ('profile','statuses','replies')
            AND NOT jobs.payload ? 'forceNext' AND jobs.created_at>clock_timestamp()-interval '1 second' THEN
        EXISTS (SELECT FROM provider_cooldowns WHERE provider='fxembed_pool' AND retry_at>now())
        OR NOT (""" + pool_limits.admitted("jobs.payload->>'timerTurn'") + ") ELSE true END")


def eligible(lane, due, provider):
    from . import source_review

    conditions = handoff.eligible(lane, due)
    if lane in ("source", "archive", "all", "mirror", "pool"):
        conditions += source_review.eligible(provider)
    return conditions + sql.SQL(""" AND NOT EXISTS (
        SELECT FROM provider_cooldowns WHERE provider={} AND retry_at>now())""").format(
        provider
    )


def ready_alternatives():
    """Read-only view of eligible jobs. No leases, counters, or per-job queries."""
    readers = []
    history = sql.SQL("")
    for lane, enabled, candidates in (
        ("pool", pool_client.enabled(), pool_progress.CANDIDATES),
        ("mirror", sources.secondary_origin(), mirror_progress.CANDIDATES),
    ):
        if enabled:
            recent, joins, _, due, provider, extra = alternate(lane)
            history += recent
            readers.append(
                sql.SQL("""SELECT jobs.job_id,{}::text AS provider FROM jobs {}
                WHERE jobs.state='ready' AND jobs.attempts<jobs.max_attempts AND {}
                {} AND {}""").format(
                    provider, joins, candidates, extra, eligible(lane, due, provider)
                )
            )
    if not readers:
        return sql.SQL(
            "SELECT NULL::bigint AS job_id,NULL::text AS provider WHERE false"
        )
    return sql.SQL("WITH {} readers AS ({}) SELECT * FROM readers").format(
        history, sql.SQL(" UNION ALL ").join(readers)
    )
