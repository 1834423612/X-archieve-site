"""Compile the configured reader capabilities once per queue scan, never per job."""

from psycopg import sql
from psycopg.types.json import Jsonb

from . import pool_limits, source_manager
from . import source_registry as registry

# Direct readers share a checkout only when several are already queued.
# Limit one transaction's share of work, leaving room for other lanes.
MAX_DIRECT_BATCH = 8


def batch_candidates(eligible, order, slots, *, pool, picked):
    """Rank once, pick independent owners, then lock only the requested rows.

    The active-lease fence covers earlier transactions. A batch must also
    fence siblings and limit recovery probes within its *own* snapshot.
    """
    if pool:
        fields = sql.SQL("subject.uid, subject.handle, ({}) AS operation").format(sql.SQL(pool_limits.OPERATION))
        recovery = sql.SQL("""LEFT JOIN recovery_slots r ON r.route=f.operation
            WHERE r.slots IS NULL OR f.position<=r.slots""")
    else:
        fields = sql.SQL("""coalesce(jobs.payload->>'anchorUserId', jobs.payload->>'userId',
                jobs.payload->>'checkpointOwner', public_job_owner(jobs.payload)) AS uid,
            coalesce(jobs.payload->>'handle',jobs.payload->>'replyHandle') AS handle,
            CASE WHEN h.retry_at IS NOT NULL THEN h.source||':'||h.route||':'||h.pagination::text END AS operation""")
        recovery = sql.SQL("WHERE f.operation IS NULL OR f.position=1")
    chosen = sql.SQL(",chosen") if picked != sql.SQL("") else sql.SQL("")
    return sql.SQL("""ranked AS (
        SELECT jobs.job_id, jobs.xmin AS revision, {fields}{picked},
               jobs.payload->>'id' AS pid, jobs.payload->>'scope' AS scope,
               row_number() OVER (ORDER BY {order}) AS pos {eligible}
    ), firsts AS (
        SELECT *, min(pos) OVER (PARTITION BY uid) AS by_uid,
                  min(pos) OVER (PARTITION BY handle) AS by_handle,
                  min(pos) OVER (PARTITION BY pid) AS by_post,
                  min(pos) OVER (PARTITION BY scope) AS by_scope
        FROM ranked
    ), independent AS (
        SELECT job_id,revision,pos,operation{chosen},
               row_number() OVER (PARTITION BY operation ORDER BY pos) AS position
        FROM firsts
        WHERE (uid IS NULL OR pos=by_uid) AND (handle IS NULL OR pos=by_handle)
          AND (pid IS NULL OR pos=by_post) AND (scope IS NULL OR pos=by_scope)
    ), ordered AS (
        SELECT f.job_id,f.revision{chosen} FROM independent f
        {recovery}
        ORDER BY f.pos
    ), candidate AS (
        -- Lock inside the lateral so skipped or concurrently edited rows
        -- leave their seat open. The revision prevents leasing a new payload.
        SELECT live.job_id{chosen} FROM ordered f CROSS JOIN LATERAL (
            SELECT jobs.job_id FROM jobs
            WHERE jobs.job_id=f.job_id AND jobs.xmin=f.revision
            FOR UPDATE OF jobs SKIP LOCKED
        ) live LIMIT {slots})""").format(
            fields=fields, picked=picked, chosen=chosen, eligible=eligible, order=order,
            recovery=recovery, slots=sql.Literal(slots),
        )


def initial_listing_sql(alias, *, verified=False):
    """SQL equivalent of capture_plan.initial_listing for a joined targets row.

    A pool profile lookup is admissible even if the verified author's article
    endpoint is disabled. The later listing has its own admission decision.
    """
    return sql.SQL("""CASE WHEN {owner}{policy} @>
        '{{"original":false,"reply":false,"repost":false,"article":true}}'::jsonb THEN 'articles'
        WHEN {policy}->'reply'='false'::jsonb THEN 'statuses' ELSE 'replies' END""").format(
        owner=sql.SQL("{}.user_id IS NOT NULL AND ").format(sql.Identifier(alias)) if verified else sql.SQL(""),
        policy=sql.Identifier(alias, "capture_policy"),
    )


def supported(node, operation):
    if node.enabled and node.operations == registry.OPERATIONS:
        return sql.SQL("")
    return sql.SQL(" AND ({})=ANY({}::text[])").format(
        sql.SQL(operation), sql.Literal(sorted(node.operations) if node.enabled else [])
    )


def pool_held(held):
    """A removed capability cannot reserve work against the other readers."""
    node = registry.source("pool")
    op = "CASE WHEN jobs.job_type='status' THEN 'conversation' ELSE jobs.payload->'pool'->>'route' END"
    return sql.SQL("({}{})").format(held, supported(node, op))


def secondary(lane):
    if lane == "pool":
        return supported(registry.source("pool"), pool_limits.OPERATION)
    return supported(registry.source("mirror"), """CASE
        WHEN jobs.job_type='status' THEN CASE WHEN jobs.payload->'capturePolicy'->'comments'='false'::jsonb
                                             THEN 'status' ELSE 'conversation' END
        WHEN mt.user_id IS NULL THEN 'profile' ELSE list.variant END""")


def mixed_threads(alternatives):
    """Lend only new automatic reply heads to an alternative.

    The recent read snapshot is shared across the batch. Keep manual probes,
    authenticated continuations and outage handoffs available. Limit recovery
    to one real lease per affected owner. No extra per-post query or timer.
    """
    if not alternatives:
        return sql.SQL("")
    return sql.SQL(""" AND (jobs.job_type<>'status' OR jobs.payload->>'replyQueue' IS DISTINCT FROM 'true'
        OR jobs.payload ?| ARRAY['publicHandoff','publicReview','forceNext','replyCheck']
        OR jobs.last_error_code IS NOT NULL OR pc.cursor IS NOT NULL OR subject.saved ? 'next'
        OR NOT EXISTS (SELECT FROM unnest({}::text[]) AS peer(name)
              WHERE NOT EXISTS (SELECT FROM provider_cooldowns d WHERE d.provider=peer.name AND d.retry_at>now()))
        OR subject.uid IS NULL OR subject.uid NOT IN (
            SELECT m.owner_id FROM mixed_threads m
            WHERE m.latest>now()-CASE WHEN m.failures>=8 THEN interval '5 minutes'
                                      WHEN m.failures>=5 THEN interval '2 minutes'
                                      ELSE interval '45 seconds' END
               OR EXISTS (SELECT FROM jobs live WHERE live.state='leased'
                         AND live.job_type='status' AND starts_with(live.lease_owner,'pool-')
                         AND live.lease_until>now() AND live.payload ? 'replyQueue'
                         AND live.payload->>'userId'=m.owner_id)))""").format(sql.Literal(alternatives))


# A parked, verified pair may only lack today's public profile. This
# predicate chooses the operation, never certifies the pages. Before using
# them the worker rechecks the owner, policy, scope, lease and receipt.
PENDING_PROFILE = sql.SQL("""(jobs.job_type='timeline' AND jobs.payload->'pool' ? 'awaitProfile'
    AND jobs.payload->'refreshProfile'='true'::jsonb AND jobs.payload->'recent'='true'::jsonb
    AND NOT jobs.payload ?| ARRAY['profileRoute','privateUid','loginRequired','requiresLogin',
                                  'backlog','recoveryRoute','anchorPostId','publicReview']
    AND jobs.payload->'pool'->>'uid'=jobs.payload->>'anchorUserId')""")


def direct_permits(operation):
    return any(node.permits(operation) for node in registry.direct())


def customized():
    first = registry.source("official")
    paid = registry.source("twitterapi")
    return (not first.enabled or first.operations != registry.OPERATIONS or registry.peers()
            or not paid.enabled or len(paid.operations) < 4)


def issuer_key(alias="jobs", *, series=False):
    """Resolve an existing checkpoint, never a job's chosen *next* reader.

    An old, unnamed cursor was issued by the default anonymous service. A
    removed/replaced issuer supplies no evidence for a different service.
    Only the ordinary page reader may start a new walk after such a change.
    """
    attr = "series" if series else "provider"
    labels = {n.issuer: getattr(n, attr) for n in registry.peers()}
    official = registry.source("official")
    legacy = getattr(official, attr) if official.enabled else None
    payload = sql.Identifier(alias, "payload")
    if not labels:
        return sql.SQL("(CASE WHEN NOT {} ? 'readerIssuer' THEN {}::text END)").format(payload, sql.Literal(legacy))
    return sql.SQL("(CASE WHEN {p} ? 'readerIssuer' THEN {labels}::jsonb->>({p}->>'readerIssuer') "
                   "ELSE {legacy}::text END)").format(
        p=payload, labels=sql.Literal(Jsonb(labels)), legacy=sql.Literal(legacy),
    )


def failed_here(alias, *, unpinned=None):
    """Validate the last anonymous failure and fence it to the actual cursor."""
    # A failed first request may have no committed issuer yet. Permit only
    # configured anonymous readers. JSON null is an explicit refusal.
    return sql.SQL("""(
        {j}.payload->'publicHandoff' @> jsonb_build_object(
            'job',{j}.job_id,'lease',{j}.lease_token,'error',{j}.last_error_code)
        AND CASE WHEN ({head}) AND NOT {j}.payload ? 'readerIssuer' THEN
            {j}.payload->'publicHandoff'->>'failed'=ANY({direct}::text[])
        ELSE {j}.payload->'publicHandoff'->>'failed'={issuer} END
    )""").format(j=sql.Identifier(alias), head=unpinned if unpinned is not None else sql.SQL("false"), issuer=issuer_key(alias),
                 direct=sql.Literal([n.provider for n in registry.direct()]))


def direct_blocked(operation, *, any_phase=False):
    """Check all compatible direct readers with one pair of anti-joins."""
    rows = [
        sql.SQL("({},{},{}::text[])").format(
            sql.Literal(n.provider), sql.Literal(n.series), sql.Literal(sorted(n.operations))
        )
        for n in registry.direct() if n.operations
    ]
    if not rows:
        return sql.SQL("true")
    return sql.SQL("""NOT EXISTS (
        SELECT FROM (VALUES {catalogue}) AS node(provider,series,operations)
        WHERE {route}=ANY(node.operations)
          AND NOT EXISTS (SELECT FROM provider_cooldowns d WHERE d.provider=node.provider AND d.retry_at>now())
          AND NOT EXISTS (SELECT FROM timeline_health h WHERE h.source=node.series
                          AND h.route={route} {phase} AND h.retry_at>now())
    )""").format(catalogue=sql.SQL(",").join(rows), route=operation,
                 phase=sql.SQL("" if any_phase else "AND NOT h.pagination"))


def health_series(provider):
    """Match the exact anonymous reader. Authenticated readers have their own gates."""
    nodes = registry.peers()
    if not nodes:
        return sql.SQL("CASE WHEN ({})='fxembed' THEN 'official' END").format(provider)
    labels = {n.provider: n.series for n in nodes}
    labels[registry.OFFICIAL] = "official"
    return sql.SQL("({}::jsonb->>({}))").format(sql.Literal(Jsonb(labels)), provider)


def lease_owner(owner):
    """A label on the fenced lease records which peer owns the current turn."""
    nodes = registry.peers()
    if not nodes:
        return owner
    labels = {n.provider: n.series + "/" for n in nodes}
    return sql.SQL("coalesce({}::jsonb->>c.chosen,'') || {}").format(sql.Literal(Jsonb(labels)), owner)


def _choices(*, spread):
    # Produce an ordered relation of eligible readers, with no connection
    # checkout or DNS resolution. Active counts are hints. The in-process
    # gate and the durable provider fence revalidate before actual I/O.
    nodes = registry.direct()
    values = []
    for operation in sorted(registry.OPERATIONS):
        for rank, (node, score) in enumerate(source_manager.ranked(nodes, operation)):
            seats = 0
            if spread and not any(score[:2]):
                seats = min(MAX_DIRECT_BATCH, source_manager.room(node, operation))
            values.append(sql.SQL("({},{},{},{},{},{})").format(
                sql.Literal(node.provider), sql.Literal(node.series), sql.Literal(operation),
                sql.Literal(node.issuer if node.peer else ""), sql.Literal(rank), sql.Literal(seats),
            ))
    if not values:
        return sql.SQL("SELECT NULL::text,NULL::text,NULL::text,NULL::text,0,0 WHERE false")
    return sql.SQL("VALUES ") + sql.SQL(",").join(values)


def plan(default_provider, *, spread=False):
    """A lateral choice is only needed with a custom catalogue. Missing permission
    produces no reader and cannot consume a lease. Legacy cursors belong to
    the original official endpoint. Secret pool tickets use their own adapter.
    """
    paid = registry.source("twitterapi")
    # Scope continuity to both the node and the operation. A cooling issuer
    # remains installed, so it cannot accidentally force repeated head reads.
    # Materialize one candidate list per operation and page type, including
    # an issuer map for disabled-vs-cooling decisions. The expensive health
    # checks scale with the catalogue, not the size of the job backlog.
    # Only a burst needs weighted distribution. At most eight copies per
    # reader, prepared once per operation, never expanded per waiting job.
    seats = sql.SQL("")
    expand = sql.SQL("")
    first = sql.SQL("")
    unpinned = sql.SQL("routing.available[1]")
    if spread:
        expand = sql.SQL("CROSS JOIN LATERAL generate_series(1,greatest(1,route.seats)) AS b(seat)")
        first = sql.SQL(" AND b.seat=1")
        seats = sql.SQL(""",array_agg(route.reader ORDER BY b.seat,route.rank)
            FILTER (WHERE d.provider IS NULL AND t.source IS NULL AND b.seat<=route.seats) AS free""")
        unpinned = sql.SQL("""coalesce(routing.free[1+mod(jobs.job_id,nullif(cardinality(routing.free),0))::int],
                                       routing.available[1])""")
    catalogue = sql.SQL("""reader_groups AS MATERIALIZED (
        SELECT route.operation, phase.paged,
               jsonb_object_agg(route.issuer,route.reader) AS issuers,
               array_agg(route.reader ORDER BY route.rank)
                   FILTER (WHERE d.provider IS NULL AND t.source IS NULL{first}) AS available{seats}
        FROM ({choices}) AS route(reader,series,operation,issuer,rank,seats)
        {expand}
        CROSS JOIN (VALUES (false),(true)) phase(paged)
        LEFT JOIN provider_cooldowns d ON d.provider=route.reader AND d.retry_at>now()
        LEFT JOIN timeline_health t ON t.source=route.series
            AND t.route=route.operation AND t.pagination=phase.paged AND t.retry_at>now()
        GROUP BY route.operation,phase.paged), """).format(choices=_choices(spread=spread), first=first, seats=seats, expand=expand)
    join = sql.SQL("""
    LEFT JOIN targets binding ON jobs.job_type='timeline' AND binding.handle=jobs.payload->>'handle'
    LEFT JOIN source_progress cursor_state ON jobs.job_type IN ('timeline','status')
        AND cursor_state.scope=coalesce(jobs.payload->>'scope',jobs.job_id::text)||':fxembed'
    CROSS JOIN LATERAL (SELECT CASE
        WHEN jobs.job_type='poll_refresh' THEN 'status'
        WHEN jobs.job_type='status' THEN CASE
          WHEN jobs.payload->>'replyCheck'='root' OR jobs.payload->'capturePolicy'->'comments'='false'::jsonb
          THEN 'status' ELSE 'conversation' END
        WHEN jobs.job_type='window' THEN 'window'
        WHEN jobs.payload ? 'anchorPostId' AND NOT jobs.payload ? 'anchorUserId' THEN 'status'
        WHEN {profile} AND cursor_state.scope IS NULL THEN 'profile'
        WHEN jobs.last_error_code IN ('profile_suspected','profile_suspended')
              OR jobs.payload ? 'reviewParked' THEN 'profile'
        WHEN binding.user_id IS NULL AND coalesce(jobs.payload->>'userId',jobs.payload->>'anchorUserId') IS NULL
              AND jobs.payload->>'byHandle' IS DISTINCT FROM 'true' THEN 'profile'
        ELSE coalesce(jobs.payload->>'profileRoute', {listing})
        END AS operation OFFSET 0) request_shape
    LEFT JOIN reader_groups routing ON routing.operation=request_shape.operation
        AND routing.paged=(cursor_state.cursor IS NOT NULL)
    CROSS JOIN LATERAL (SELECT CASE WHEN cursor_state.cursor IS NOT NULL
        THEN routing.issuers->>coalesce(jobs.payload->>'readerIssuer','') END AS pinned OFFSET 0) affinity
    CROSS JOIN LATERAL (SELECT CASE
        WHEN jobs.job_type NOT IN ('status','timeline','window','poll_refresh') THEN ''
        WHEN jobs.payload->>'source'='twitterapi' THEN
            CASE WHEN (CASE jobs.job_type WHEN 'status' THEN 'status' WHEN 'window' THEN 'window'
                              WHEN 'timeline' THEN 'statuses' END)=ANY({paid}::text[])
                       AND (jobs.job_type<>'timeline' OR binding.handle IS NULL OR binding.user_id IS NOT NULL
                            OR 'profile'=ANY({paid}::text[]))
                 THEN 'twitterapi' END
        WHEN ({provider}) IS DISTINCT FROM 'fxembed' THEN coalesce(({provider}), '')
        WHEN affinity.pinned IS NOT NULL THEN
            CASE WHEN affinity.pinned=ANY(routing.available)
                   AND (affinity.pinned='fxembed' OR NOT jobs.payload ?| ARRAY['privateUid','loginRequired','requiresLogin'])
                 THEN affinity.pinned END
        WHEN jobs.payload ?| ARRAY['privateUid','loginRequired','requiresLogin'] THEN
            CASE WHEN 'fxembed'=ANY(routing.available) THEN 'fxembed' END
        WHEN jobs.last_error_code='source_check' AND jobs.payload->'publicReview'->>'job'=jobs.job_id::text
             AND (jobs.payload->'publicReview'->>'until')::bigint>extract(epoch FROM now()) THEN (
            SELECT reader FROM unnest(routing.available) WITH ORDINALITY AS node(reader,pos)
            WHERE NOT jobs.payload->'publicReview'->'tried' ? reader ORDER BY pos LIMIT 1)
        WHEN jobs.run_after>now() AND jobs.payload ? 'publicHandoff' THEN
            CASE WHEN routing.available[1]=jobs.payload->'publicHandoff'->>'failed' THEN routing.available[2]
                 ELSE routing.available[1] END
        ELSE {unpinned}
        END AS provider OFFSET 0) dispatch
    """).format(provider=default_provider, listing=initial_listing_sql("binding"), unpinned=unpinned,
                profile=PENDING_PROFILE, paid=sql.Literal(sorted(paid.operations) if paid.enabled else []))
    return catalogue, join, sql.SQL("dispatch.provider")
