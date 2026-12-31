"""Lease public reads and pool-only continuations without moving another source's cursor."""

from psycopg import sql

from . import pool_limits
from .ingest import FIRST_CAPTURE
from .pool_client import articles_enabled


def batch_candidates(eligible, order, slots):
    # The active-lease guard only sees previous transactions. Within this
    # statement also keep the highest-priority job per *known* identity.
    # Skip a concurrently edited row instead of leasing its new payload.
    return sql.SQL("""ranked AS (
        SELECT jobs.job_id, jobs.xmin AS revision, subject.uid, subject.handle,
               jobs.payload->>'id' AS pid, jobs.payload->>'scope' AS scope,
               ({op}) AS operation,
               row_number() OVER (ORDER BY {}) AS pos {}
    ), firsts AS (
        SELECT *, min(pos) OVER (PARTITION BY uid) AS by_uid,
                  min(pos) OVER (PARTITION BY handle) AS by_handle,
                  min(pos) OVER (PARTITION BY pid) AS by_post,
                  min(pos) OVER (PARTITION BY scope) AS by_scope
        FROM ranked
    ), independent AS (
        SELECT job_id,revision,pos,operation,
               row_number() OVER (PARTITION BY operation ORDER BY pos) AS position
        FROM firsts
        WHERE (uid IS NULL OR pos=by_uid) AND (handle IS NULL OR pos=by_handle)
          AND (pid IS NULL OR pos=by_post) AND (scope IS NULL OR pos=by_scope)
    ), candidate AS (
        SELECT jobs.job_id FROM independent f JOIN jobs ON jobs.job_id=f.job_id AND jobs.xmin=f.revision
        LEFT JOIN recovery_slots r ON r.route=f.operation
        WHERE r.slots IS NULL OR f.position<=r.slots
        ORDER BY f.pos FOR UPDATE OF jobs SKIP LOCKED LIMIT {})""").format(order, eligible, sql.Literal(slots), op=sql.SQL(pool_limits.OPERATION))


# Also used by expired lease cleanup, where only jobs is in scope.
CANDIDATES = sql.SQL("""jobs.job_type IN ('timeline','status') AND jobs.payload->>'source'='fxembed'
    AND (jobs.state='ready' OR (jobs.state='leased' AND jobs.lease_until<now()))
    AND NOT starts_with(jobs.dedupe_key,'enrich:')
    AND NOT jobs.payload ?| ARRAY['anchorPostId','privateUid','mark','loginRequired','requiresLogin']
    AND ((coalesce(jobs.payload->>'profileRoute','replies') IN ('replies','statuses','media')
          AND coalesce(jobs.payload->>'recoveryRoute','replies') IN ('replies','statuses','media'))
         OR (jobs.job_type='timeline' AND jobs.payload->>'profileRoute'='articles'
             AND coalesce(jobs.payload->>'recoveryRoute','articles')='articles'))
    AND (jobs.last_error_code IS NULL OR jobs.last_error_code ~ '^http_5[0-9]{2}$'
        OR (jobs.last_error_code='http_429' AND jobs.attempts>0 AND jobs.run_after<=now())
        OR (jobs.job_type='status' AND jobs.last_error_code='issuer_retry'
            AND jobs.payload->'publicReview'->>'job'=jobs.job_id::text
            AND jobs.payload->'publicReview'->'denied' ? 'fxembed'
            AND NOT jobs.payload->'publicReview'->'tried' ? 'fxembed_pool'
            AND (jobs.payload->'publicReview'->>'until')::bigint<=extract(epoch FROM now()))
        OR jobs.last_error_code IN ('route_cooling','page_budget','invalid_response','http_408','source_check',
           'ReadTimeoutError','TimeoutError','ConnectTimeoutError','ConnectionResetError',
           'ConnectionError','NewConnectionError','NameResolutionError','ProtocolError','URLError'))""")

# Bound the shared lookback by jobs_collection_recent_idx. Group once, not one
# history scan per backlog job. A different tab is still an independent read.
_SUBJECT = sql.SQL(""" LEFT JOIN targets pt ON jobs.job_type='timeline' AND pt.handle=jobs.payload->>'handle'
    LEFT JOIN posts pp ON jobs.job_type='status' AND pp.post_id=jobs.payload->>'id'
    LEFT JOIN source_progress pc ON pc.scope=coalesce(jobs.payload->>'scope',jobs.job_id::text)||':fxembed'
    CROSS JOIN LATERAL (SELECT
        -- The official reader can finish a tab while the pool is cold.
        -- Admit only a forward transition for the verified same owner.
        CASE WHEN jobs.job_type='timeline' AND jobs.payload->'pool'->'uid'=to_jsonb(pt.user_id)
             -- Earlier workers also saved a route-scoped listing flag without a page count.
             AND ((jobs.payload->'pool'->'paged'='true'::jsonb AND jobs.payload->'pool' ? 'pages')
                  OR (jobs.payload->'pool'->'listing'='true'::jsonb
                      AND NOT jobs.payload->'pool' ?| ARRAY['paged','next','pages']))
             AND ((jobs.payload->'pool'->>'route'='replies' AND jobs.payload->>'profileRoute'='statuses')
                  OR (jobs.payload->'pool'->>'route' IN ('replies','statuses') AND jobs.payload->>'profileRoute'='media'))
             THEN NULL ELSE jobs.payload->'pool' END AS saved,
        coalesce(jobs.payload->>'profileRoute',
                 CASE WHEN jobs.payload->'pool' ? 'next' AND jobs.payload->'pool'->>'route' IN ('replies','statuses')
                      THEN jobs.payload->'pool'->>'route' END,
                 CASE WHEN pt.user_id IS NOT NULL AND pt.capture_policy @>
                           '{"original":false,"reply":false,"repost":false,"article":true}'::jsonb THEN 'articles'
                      WHEN pt.capture_policy->>'reply'='false' THEN 'statuses' ELSE 'replies' END) AS route,
        CASE WHEN jobs.job_type='status' THEN 'status'
             WHEN pt.user_id IS NULL THEN 'profile' ELSE 'listing' END AS stage,
        CASE WHEN jobs.job_type='timeline' THEN pt.user_id
             ELSE coalesce(pp.author_user_id,jobs.payload->>'userId',jobs.payload->>'checkpointOwner',
                 jobs.payload->>'replyOwnerId') END AS uid,
        coalesce(jobs.payload->>'handle',jobs.payload->>'replyHandle') AS handle) subject""")
JOINS = _SUBJECT + sql.SQL("""
    LEFT JOIN recent ON recent.kind=jobs.job_type
        AND recent.subject_key=CASE WHEN jobs.job_type='status' THEN jobs.payload->>'id'
                                   ELSE coalesce('uid:'||pt.user_id,pt.handle) END""")

# A plain aggregated join can be rescanned for every eligible timeline.
RECENT = sql.SQL("""pool_reads AS MATERIALIZED (
        SELECT j.job_type AS kind,
            CASE WHEN j.job_type='status' THEN j.payload->>'id'
                 ELSE coalesce('uid:'||coalesce(j.payload->>'anchorUserId',j.payload->>'userId',rt.user_id),
                               j.payload->>'handle') END AS subject_key,
            j.payload->'pool' ? 'status' AS did_status,
            j.payload->'pool' ? 'profile' AS did_profile,
            coalesce(j.payload->'pool'->>'route',j.payload->>'profileRoute','replies') AS tab,
            j.payload->'pool' ?| ARRAY['listing','next'] AS checked,
            j.payload->'pool' ?| ARRAY['paged','next'] AS paged,
            CASE WHEN j.job_type='status' AND j.payload->>'replyQueue'='true'
                   AND q.last_route='conversation' AND q.last_status=200
                   AND NOT j.payload ?| ARRAY['privateUid','loginRequired','requiresLogin','mark']
                 THEN j.payload->>'userId' END AS owner_id, q.last_at,
            (NOT q.last_ok AND j.payload->'pool'->>'issue'='pool_mixed') IS TRUE AS mixed
        FROM jobs j LEFT JOIN targets rt ON j.job_type='timeline' AND rt.handle=j.payload->>'handle'
        LEFT JOIN LATERAL (SELECT last_at,last_route,last_ok,last_status FROM queue_job_sources
                           WHERE job_id=j.job_id AND source='pool' OFFSET 0) q ON true
        WHERE j.job_type IN ('timeline','status') AND j.payload->>'source'='fxembed'
            -- Bound candidates by the ten-minute window plus one 15-minute lease.
            -- Only legacy jobs without a pool metric use the shared update time.
            AND j.updated_at>now()-interval '25 minutes' AND j.payload ? 'pool'
            AND coalesce(q.last_at,j.updated_at)>now()-interval '10 minutes'
    ), recent AS MATERIALIZED (
        SELECT kind,subject_key,bool_or(did_status) AS did_status,bool_or(did_profile) AS did_profile,
               array_agg(tab) FILTER (WHERE checked) AS checked_tabs,
               array_agg(tab) FILTER (WHERE paged) AS paged_tabs
        FROM pool_reads GROUP BY 1,2
    ), mixed_threads AS MATERIALIZED (
        -- Local validation failures can be correlated by author even on HTTP 200.
        -- Ignore other routes, count distinct posts, clear evidence on a clean read.
        SELECT owner_id, max(last_at) AS latest, count(DISTINCT subject_key) AS failures
        FROM (SELECT *, max(last_at) FILTER (WHERE NOT mixed) OVER (PARTITION BY owner_id) AS recovered
              FROM pool_reads WHERE owner_id IS NOT NULL) s
        WHERE mixed AND (recovered IS NULL OR recovered<last_at)
        GROUP BY owner_id HAVING count(DISTINCT subject_key)>=3
    ), """)

# As the clock crosses a quota deadline, all free readers otherwise wake
# together and reserve the same operation. A real lease under the existing
# ownership lock is the probe. It expires or finishes like any other lease.
# Don't wake every reader at once when the first probe window ends.
# Charge existing live leases and new picks against the same route budget.
RECENT += sql.SQL("""recovering AS MATERIALIZED (
    SELECT split_part(provider, ':', -1) AS route,
           CASE WHEN max(retry_at)>=now()-interval '15 seconds' THEN 1
                WHEN max(retry_at)>=now()-interval '30 seconds' THEN 2
                ELSE 4 END AS capacity
    FROM provider_cooldowns WHERE starts_with(provider, 'fxembed_pool:')
      AND retry_at BETWEEN now()-interval '45 seconds' AND now()
    GROUP BY 1
), recovering_busy AS MATERIALIZED (
    SELECT ({op}) AS route, count(*) AS active FROM jobs {subject}
    WHERE jobs.state='leased' AND jobs.lease_until>clock_timestamp()
      AND starts_with(jobs.lease_owner,'pool-')
      AND jobs.job_type IN ('timeline','status')
      AND ({op}) IN (SELECT route FROM recovering)
    GROUP BY 1
), recovery_slots AS MATERIALIZED (
    SELECT route, capacity-coalesce(active,0) AS slots
    FROM recovering LEFT JOIN recovering_busy USING (route)
), """).format(op=sql.SQL(pool_limits.OPERATION), subject=_SUBJECT)

# A local transport backoff can use another endpoint. Explicit provider waits
# and target holds are applied by the shared claim query before leasing.
# Uncorrelated membership checks let PostgreSQL hash the denied IDs and
# handles once. A first lookup can have only a handle, or just a post ID.
ELIGIBLE = sql.SQL(" AND " + pool_limits.CLAIM) + sql.SQL(""" AND (jobs.state='ready' OR jobs.lease_until<now())
    -- Prune finished pool walks before joining recent history or looking
    -- up authors. They cannot turn back into first-page candidates.
    AND ((subject.saved ? 'paged') IS NOT TRUE OR subject.saved ? 'next')
    -- Two known pool pages yielded to a fresh head. Do not read page
    -- three until that head has a real continuation and needs help.
    AND ((subject.saved ? 'awaitHead') IS NOT TRUE OR (
        pc.cursor IS NOT NULL AND pc.provider='fxembed' AND pc.mode='timeline'
        AND pc.target=subject.handle AND pc.endpoint='fxembed-v2-profile-'||subject.route))
    -- Two duplicate-only peer pages after the issuer matched the old head.
    -- Moving a stalled head to history doesn't restore the issuer. Keep
    -- the standby ticket parked until the original checkpoint changes.
    AND ((subject.saved ? 'matchedOverlap') IS NOT TRUE OR pc.cursor IS NULL OR pc.pages<>1
         OR (jobs.payload->'matchedAnchors'='true'::jsonb) IS NOT TRUE)
    AND coalesce(""" + pool_limits.ticket_due("jobs") + """<=extract(epoch FROM now()),true)
    AND NOT coalesce(
        jobs.payload->'publicHandoff'->>'job'=jobs.job_id::text
        AND jobs.payload->'publicHandoff'->>'lease'=jobs.lease_token::text
        AND jobs.payload->'publicHandoff'->'failed'='null'::jsonb, false)
    AND (jobs.run_after<=now() OR """ + pool_limits.handoff_ready("jobs") + """)
    -- Do not start a second walk on a healthy listing. Continue a genuine
    -- handoff, or wake its parked ticket if the owner can no longer advance.
    -- Neither a first-page failure on another route nor an ordinary page
    -- budget says anything about the health of the next page here.
    AND (subject.stage<>'listing'
         OR (subject.saved ? 'next' AND NOT subject.saved ? 'standby')
         OR (pc.cursor IS NULL AND (subject.route<>'articles' OR coalesce(pc.pages,0)=0))
         OR jobs.last_error_code IS NOT NULL AND jobs.last_error_code<>'page_budget'
         OR jobs.state='leased'
         OR EXISTS (SELECT FROM provider_cooldowns WHERE provider='fxembed' AND retry_at>now())
         OR EXISTS (SELECT FROM timeline_health h WHERE h.source='official'
                    AND h.route=subject.route AND h.pagination AND h.retry_at>now())
         OR (jobs.run_after<now()-interval '15 minutes' AND pc.updated_at<now()-interval '15 minutes'))
    AND CASE
        WHEN subject.saved ? 'next' THEN
            ((subject.stage='listing' AND NOT subject.saved ? 'listing'
            AND subject.saved->>'route'=subject.route AND subject.saved->'uid'=to_jsonb(pt.user_id))
              OR (subject.stage='status' AND subject.saved->>'post'=jobs.payload->>'id'
                  AND subject.saved->>'ranking'=coalesce(jobs.payload->>'ranking','likes')))
            AND jsonb_typeof(subject.saved->'next')='string'
            AND length(subject.saved->>'next') BETWEEN 51 AND 6003
            AND subject.saved->>'next' ~ '^p1[.][A-Za-z0-9_-]+$'
        WHEN subject.stage='status' THEN
            -- A healthy issuer owns its next page. During an outage start
            -- an independent walk once, never export an anonymous cursor.
            (recent.did_status IS NOT TRUE AND NOT coalesce(subject.saved ? 'status',false)
                AND pc.cursor IS NULL AND coalesce(pc.pages,0)=0
                AND pc.endpoint IS NULL AND NOT jobs.payload ? 'replyTraversal')
            -- Legacy heads had no ticket. Give one overdue, still partial
            -- conversation a new pool walk. Success and failure set paged.
            OR (subject.saved->'status'='true'::jsonb AND NOT subject.saved ? 'paged'
                AND pc.endpoint='fxembed-v2-conversation' AND pc.reply_state='partial'
                AND jobs.run_after<=now()-interval '90 seconds' AND jobs.last_error_code IS NULL)
            -- A generic issuer error has already waited its full window.
            -- No export of its cursor and no second walk on a finished tab.
            OR (jobs.last_error_code='issuer_retry' AND pc.endpoint='fxembed-v2-conversation'
                AND pc.reply_state='partial' AND NOT coalesce(subject.saved ? 'paged',false))
            OR (pc.cursor IS NOT NULL AND pc.endpoint='fxembed-v2-conversation'
                AND NOT coalesce(subject.saved ? 'paged',false)
                AND (EXISTS (SELECT FROM provider_cooldowns
                             WHERE provider='fxembed' AND retry_at>now())
                     OR jobs.last_error_code ~ '^http_5[0-9]{2}$'
                     OR jobs.last_error_code IN ('http_408','http_429','ReadTimeoutError','TimeoutError','ConnectTimeoutError',
                         'ConnectionResetError','ConnectionError','NewConnectionError','NameResolutionError',
                         'ProtocolError','URLError')
                     OR (jobs.state='leased' AND jobs.lease_until<now())))
        WHEN subject.stage='listing' AND subject.saved ? 'listing' THEN
            -- One transition probe for a recent successful pool head on a stalled anonymous job.
            jobs.last_error_code ~ '^http_5[0-9]{2}$' AND jobs.updated_at>now()-interval '15 minutes'
            AND subject.saved->'listing'='true'::jsonb AND subject.saved ? 'added'
            AND NOT subject.saved ? 'paged' AND (subject.route=ANY(recent.paged_tabs)) IS NOT TRUE
        WHEN subject.stage='listing' THEN
            NOT coalesce(subject.saved ? 'paged',false)
            AND (subject.route=ANY(recent.checked_tabs)) IS NOT TRUE
        ELSE NOT coalesce(subject.saved ? subject.stage,false)
    END
    AND (subject.uid IN (SELECT user_id FROM protected_authors
        UNION ALL SELECT user_id FROM remote_accounts WHERE resolved_at IS NULL AND user_id IS NOT NULL)) IS NOT TRUE
    AND (subject.handle IN (SELECT handle FROM protected_authors
        UNION ALL SELECT handle FROM remote_accounts WHERE resolved_at IS NULL)) IS NOT TRUE
    AND (jobs.payload->>'userId' IS NULL OR jobs.payload->>'userId'=subject.uid)
    AND (jobs.payload->>'anchorUserId' IS NULL OR jobs.payload->>'anchorUserId'=subject.uid)
    AND (jobs.payload->>'checkpointOwner' IS NULL OR jobs.payload->>'checkpointOwner'=subject.uid)
    AND (
        (jobs.job_type='timeline' AND pt.source='fxembed' AND pt.state IN ('syncing','waiting','ready')
         AND pt.handle ~ '^[a-z0-9_]{1,15}$'
         AND ((pt.user_id IS NULL AND recent.did_profile IS NOT TRUE)
              OR pt.user_id ~ '^[1-9][0-9]{0,31}$'))
        OR (jobs.job_type='status' AND jobs.payload->>'id' ~ '^[1-9][0-9]{0,31}$'
         AND coalesce(jobs.payload->>'ranking','likes') IN ('likes','recency')
         AND jobs.payload->>'mirrorCursor' IS DISTINCT FROM 'true'
         AND NOT jobs.payload ?| ARRAY['cursor','mirrorIssuer','sourceRefused']
         AND coalesce(pp.availability,'unknown') IN ('unknown','available')
         AND (subject.uid IN (SELECT user_id FROM targets WHERE state='disabled')) IS NOT TRUE
         AND (subject.handle IN (SELECT handle FROM targets WHERE state='disabled')) IS NOT TRUE
         -- public_reply_targets already checks exclusions, protection and
         -- disappearance for this exact root and owner. Do not scan twice.
         AND CASE WHEN jobs.payload ? 'replyQueue' THEN EXISTS (SELECT FROM public_reply_targets r
             WHERE r.post_id=pp.post_id AND r.user_id=jobs.payload->>'userId'
             AND r.handle=jobs.payload->>'replyHandle')
           ELSE NOT EXISTS (SELECT FROM exclusions e WHERE e.post_id=jobs.payload->>'id')
             AND NOT public_post_locked(jobs.payload->>'id',subject.uid)
             AND NOT EXISTS (SELECT FROM remote_posts r WHERE r.post_id=jobs.payload->>'id'
                             AND r.resolved_at IS NULL) END
         AND (NOT jobs.payload ? 'replyRechecks' OR (pp.selected_version_id IS NOT NULL
             AND NOT pp.is_stub AND pp.author_user_id=jobs.payload->>'replyOwnerId')))
    )""")

def eligible():
    if not articles_enabled():
        return ELIGIBLE + sql.SQL(" AND subject.route<>'articles'")
    return ELIGIBLE + sql.SQL(""" AND (subject.route<>'articles' OR
        (subject.stage='listing' AND coalesce(pt.capture_policy->'article',pt.capture_policy->'original') IS DISTINCT FROM 'false'::jsonb))""")


# Issuer affinity prevents competing walks but should not monopolize a slot.
# Rotate at quantum boundaries. Age waiting heads into the active group and
# order that group by last service, preserving first-capture submission order.
RANK = sql.SQL("""CASE WHEN greatest(jobs.run_after,jobs.updated_at)<=now()-interval '30 seconds'
                       OR (subject.saved ? 'next' AND NOT subject.saved ? 'yielded' AND
                       CASE WHEN subject.saved->>'holdUntil' ~ '^[0-9]{{1,12}}([.][0-9]{{1,9}})?$'
                            THEN (subject.saved->>'holdUntil')::numeric>extract(epoch FROM now())
                            ELSE false END) THEN 0 ELSE 1 END,
                  CASE WHEN subject.saved ? 'next' AND NOT subject.saved ? 'holdUntil'
                           THEN jobs.updated_at+interval '1 minute'
                       WHEN subject.saved ? 'next' THEN jobs.updated_at
                            + CASE WHEN subject.saved ? 'yielded' THEN interval '1 second' ELSE interval '0' END
                       ELSE least(jobs.run_after,jobs.updated_at+interval '2 minutes') END,
                  CASE WHEN subject.stage='profile' AND jobs.priority<>{} THEN 0 ELSE 1 END,""").format(
    sql.Literal(FIRST_CAPTURE)
)
