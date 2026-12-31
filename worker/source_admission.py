"""Compile the configured reader capabilities once per queue scan, never per job."""

from psycopg import sql

from . import pool_limits, source_manager
from . import source_registry as registry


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


def customized():
    first = registry.source("official")
    paid = registry.source("twitterapi")
    return (not first.enabled or first.operations != registry.OPERATIONS or registry.peers()
            or not paid.enabled or len(paid.operations) < 4)


def _choices():
    # Produce an ordered relation of eligible readers, with no connection
    # checkout or DNS resolution. Active counts are hints. The in-process
    # gate and the durable provider fence revalidate before actual I/O.
    nodes = registry.direct()
    values = []
    for operation in sorted(registry.OPERATIONS):
        choices = [n for n in nodes if n.permits(operation)]
        choices.sort(key=lambda n: source_manager.score(n, operation))
        for rank, node in enumerate(choices):
            values.append(sql.SQL("({},{},{},{})").format(
                sql.Literal(node.provider), sql.Literal(operation),
                sql.Literal(node.issuer if node.peer else ""), sql.Literal(rank),
            ))
    if not values:
        return sql.SQL("SELECT NULL::text,NULL::text,NULL::text,0 WHERE false")
    return sql.SQL("VALUES ") + sql.SQL(",").join(values)


def plan(default_provider):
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
    catalogue = sql.SQL("""reader_groups AS MATERIALIZED (
        SELECT route.operation, phase.paged,
               jsonb_object_agg(route.issuer,route.reader) AS issuers,
               array_agg(route.reader ORDER BY route.rank)
                   FILTER (WHERE d.provider IS NULL AND t.source IS NULL) AS available
        FROM ({choices}) AS route(reader,operation,issuer,rank)
        CROSS JOIN (VALUES (false),(true)) phase(paged)
        LEFT JOIN provider_cooldowns d ON d.provider=route.reader AND d.retry_at>now()
        LEFT JOIN timeline_health t ON route.reader='fxembed' AND t.source='official'
            AND t.route=route.operation AND t.pagination=phase.paged AND t.retry_at>now()
        GROUP BY route.operation,phase.paged), """).format(choices=_choices())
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
        WHEN jobs.last_error_code IN ('profile_suspected','profile_suspended')
              OR jobs.payload ? 'reviewParked' THEN 'profile'
        WHEN binding.user_id IS NULL AND coalesce(jobs.payload->>'userId',jobs.payload->>'anchorUserId') IS NULL
              AND jobs.payload->>'byHandle' IS DISTINCT FROM 'true' THEN 'profile'
        ELSE coalesce(jobs.payload->>'profileRoute', CASE
          WHEN binding.capture_policy @> '{{"original":false,"reply":false,"repost":false,"article":true}}' THEN 'articles'
          WHEN binding.capture_policy->>'reply'='false' THEN 'statuses' ELSE 'replies' END)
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
        WHEN jobs.run_after>now() AND jobs.payload ? 'publicHandoff'
          AND routing.available[1]=jobs.payload->'publicHandoff'->>'failed' THEN routing.available[2]
        ELSE routing.available[1]
        END AS provider OFFSET 0) dispatch
    """).format(provider=default_provider,
                paid=sql.Literal(sorted(paid.operations) if paid.enabled else []))
    return catalogue, join, sql.SQL("dispatch.provider")
