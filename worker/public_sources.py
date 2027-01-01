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
    source_admission,
    source_manager,
    source_registry,
    sources,
)


def can_finish_listing(route):
    """Check static capability, never current capacity or a temporary wait.

    The legacy mirror can only supplement a walk. A direct reader or an
    enabled pool must be able to establish its endpoint.
    """
    return any(n.permits(route) for n in source_registry.direct()) or (
        pool_client.enabled() and pool_client.listing_allowed(route)
    )


def providers(route):
    readers = []
    if source_registry.source("official").permits(route):
        readers.append(provider_limit.OFFICIAL)
    if pool_client.enabled() and source_registry.source("pool").permits(route):
        readers.append(provider_limit.POOL)
    if sources.secondary_origin(route):
        readers.append(provider_limit.MIRROR)
    readers.extend(n.provider for n in source_registry.peers(route))
    return readers


# Rotate only equivalent head reads. The scheduler already allocates work
# through concurrent leases, and each provider retains its own opaque cursors.
_turn = count()


def optional_readers(db, route, *, direct_only=False):
    """Optional enrichment must not block submissions or unrelated listings."""
    try:
        return available(db, route, direct_only=direct_only)
    except (provider_limit.Waiting, route_health.Cooling):
        return ()
    except sources.SourceError as exc:
        if exc.code != "source_disabled":
            raise
        return ()


def available(db, route, *, direct_only=False):
    readers = ([n.provider for n in source_registry.direct() if n.permits(route)]
               if direct_only else providers(route))
    if not readers:
        raise sources.SourceError("No source permits this operation", "source_disabled")
    labels = {name: key for key, name in source_registry.public_labels().items() if key in readers}
    waits = db.execute(
        """SELECT CASE WHEN starts_with(provider,'fxembed_pool:') THEN 'fxembed_pool' ELSE provider END AS provider,
                  retry_at,false AS listing FROM provider_cooldowns
           WHERE provider=ANY(%s) AND retry_at>now()
           UNION ALL
           SELECT source,retry_at,true FROM timeline_health
           WHERE source=ANY(%s) AND route=%s AND NOT pagination AND retry_at>now()""",
        ([*readers, *pool_limits.keys(route)], list(labels), route),
    ).fetchall()
    blocked = {}
    for row in waits:
        name = labels.get(row["provider"], row["provider"]) if row["listing"] else row["provider"]
        row["provider"] = name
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


def head_order(readers, operation, *, optional=False, preferred=None):
    """Rank only the durable, authorized shortlist just before a fresh head."""
    readers = tuple(dict.fromkeys(readers))
    if not readers:
        return ()
    if preferred is not None:
        readers = sorted(readers, key=lambda provider: provider != preferred)
    elif len(readers) > 1:
        start = next(_turn) % len(readers)
        readers = readers[start:] + readers[:start]
    nodes = {n.provider: n for n in source_registry.direct()}
    nodes[provider_limit.POOL] = source_registry.source("pool")
    if provider_limit.MIRROR in readers:
        nodes.update((n.provider, n) for n in source_registry.mirrors(operation))
    ranked = source_manager.ranked((nodes[p] for p in readers if p in nodes), operation, preserve_ties=True)
    # An optional lookup must not occupy a preview slot or hold up a page
    # waiting for a busy reader. A manual read keeps bounded admission.
    return tuple(node.provider for node, score in ranked if not optional or not score[0])


def read_head(readers, read, *, subject=None, operation="profile", optional=False):
    """Rotate equal candidates, capping real failures even for a large directory."""
    readers = head_order(readers, operation, optional=optional)
    if not readers:
        if optional:
            return None
        raise sources.SourceError("No source permits this operation", "source_disabled")
    failures = 0
    for index, provider in enumerate(readers):
        try:
            with source_manager.select(provider), (
                sources.pool_primary()
                if provider == provider_limit.POOL
                else sources.pool_already_tried()
            ):
                return read(provider_limit.OFFICIAL if provider.startswith(source_registry.NODE) else provider)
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
            failures += 1
            if failures >= 3 or index + 1 == len(readers) or not (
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
        due += source_admission.mixed_threads([p for p in providers("conversation") if p != provider_limit.POOL])
        provider = sql.SQL("'fxembed_pool'")
    else:
        history = sql.SQL("")
        health_join = mirror_progress.JOINS_TEMPLATE.format(
            issuer=source_admission.issuer_key(), series=source_admission.issuer_key(series=True),
        )
        health_rank = mirror_progress.RANK
        due = sql.SQL("TRUE") + mirror_progress.ELIGIBLE
        if queue_metrics.defer_mirror_first_read():
            # Allow pinned pages, explicit reviews and outage handoffs.
            due += sql.SQL(""" AND (jobs.job_type<>'status' OR cp.cursor IS NOT NULL
                OR avail.blocked OR jobs.last_error_code='source_check')""")
        provider = sql.SQL("'fxembed_mirror'")
    due += source_admission.secondary(lane)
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
            {cold} ELSE true END""").format(cold=source_admission.direct_blocked(sql.SQL("subject.route")))
    return sql.SQL(""" AND CASE WHEN jobs.payload->>'timerTurn' IN ('profile','statuses','replies')
            AND NOT jobs.payload ? 'forceNext' AND jobs.created_at>clock_timestamp()-interval '1 second' THEN
        EXISTS (SELECT FROM provider_cooldowns WHERE provider='fxembed_pool' AND retry_at>now())
        OR NOT (""" + pool_limits.admitted("jobs.payload->>'timerTurn'") + ") ELSE true END")


def eligible(lane, due, provider):
    from . import source_review

    conditions = handoff.eligible(lane, due, provider)
    if lane in ("source", "archive", "all", "mirror", "pool"):
        conditions += source_review.eligible(provider)
    return conditions + sql.SQL(""" AND NOT EXISTS (
        SELECT FROM provider_cooldowns WHERE provider={} AND retry_at>now())""").format(
        provider
    )


def primary_plan(*, spread=False):
    """Identical endpoint selection and ticket exclusions for the queue and UI."""
    extra = mirror_progress.AVAILABLE
    if pool_client.enabled():
        extra += pool_transfer.available()
    provider = sql.SQL("jobs.payload->>'source'")
    if sources.secondary_origin():
        provider = sql.SQL("CASE WHEN {} THEN 'fxembed_mirror' ELSE jobs.payload->>'source' END").format(
            mirror_progress.PINNED
        )
    if not source_admission.customized():
        return sql.SQL(""), sql.SQL(""), provider, extra
    catalogue, joins, chosen = source_admission.plan(provider, spread=spread)
    return catalogue, joins, chosen, extra + sql.SQL(" AND dispatch.provider IS NOT NULL")


def ready_alternatives(*, include_direct=False):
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
    if source_registry.peers() or include_direct:
        catalogue, joins, provider, extra = primary_plan()
        selected = (sql.SQL("({})='fxembed' OR ").format(provider) if include_direct else sql.SQL(""))
        history += catalogue
        # The API translates this internal provider into an opaque series key.
        readers.append(sql.SQL("""SELECT jobs.job_id,{} AS provider FROM jobs {}
            WHERE jobs.state='ready' AND jobs.attempts<jobs.max_attempts
              AND jobs.job_type IN ('timeline','status','poll_refresh')
              AND jobs.payload->>'source'='fxembed' AND ({}starts_with({},'fxembed_node:'))
              {} AND {}""").format(provider, joins, selected, provider, extra,
                                   eligible("source", sql.SQL("jobs.run_after<=now()"), provider)))
    if not readers:
        return sql.SQL(
            "SELECT NULL::bigint AS job_id,NULL::text AS provider WHERE false"
        )
    return sql.SQL("WITH {} readers AS ({}) SELECT * FROM readers").format(
        history, sql.SQL(" UNION ALL ").join(readers)
    )
