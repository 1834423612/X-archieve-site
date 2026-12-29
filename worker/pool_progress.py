"""Lease public reads and pool-only continuations without moving another source's cursor."""

from psycopg import sql

from .pool_client import articles_enabled


def batch_candidates(eligible, order, slots):
    # The active-lease guard only sees previous transactions. Within this
    # statement also keep the highest-priority job per *known* identity.
    # Skip a concurrently edited row instead of leasing its new payload.
    return sql.SQL("""ranked AS (
        SELECT jobs.job_id, jobs.xmin AS revision, subject.uid, subject.handle,
               jobs.payload->>'id' AS pid, jobs.payload->>'scope' AS scope,
               row_number() OVER (ORDER BY {}) AS pos {}
    ), firsts AS (
        SELECT *, min(pos) OVER (PARTITION BY uid) AS by_uid,
                  min(pos) OVER (PARTITION BY handle) AS by_handle,
                  min(pos) OVER (PARTITION BY pid) AS by_post,
                  min(pos) OVER (PARTITION BY scope) AS by_scope
        FROM ranked
    ), candidate AS (
        SELECT jobs.job_id FROM firsts f JOIN jobs ON jobs.job_id=f.job_id AND jobs.xmin=f.revision
        WHERE (f.uid IS NULL OR f.pos=f.by_uid) AND (f.handle IS NULL OR f.pos=f.by_handle)
          AND (f.pid IS NULL OR f.pos=f.by_post) AND (f.scope IS NULL OR f.pos=f.by_scope)
        ORDER BY f.pos FOR UPDATE OF jobs SKIP LOCKED LIMIT {})""").format(order, eligible, sql.Literal(slots))


# Also used by expired lease cleanup, where only jobs is in scope.
CANDIDATES = sql.SQL("""jobs.job_type IN ('timeline','status') AND jobs.payload->>'source'='fxembed'
    AND (jobs.state='ready' OR (jobs.state='leased' AND starts_with(jobs.lease_owner,'pool-')))
    AND NOT starts_with(jobs.dedupe_key,'enrich:')
    AND NOT jobs.payload ?| ARRAY['anchorPostId','privateUid','mark','loginRequired','requiresLogin']
    AND ((coalesce(jobs.payload->>'profileRoute','replies') IN ('replies','statuses','media')
          AND coalesce(jobs.payload->>'recoveryRoute','replies') IN ('replies','statuses','media'))
         OR (jobs.job_type='timeline' AND jobs.payload->>'profileRoute'='articles'
             AND coalesce(jobs.payload->>'recoveryRoute','articles')='articles'))
    AND (jobs.last_error_code IS NULL OR jobs.last_error_code ~ '^http_5[0-9]{2}$'
        OR jobs.last_error_code IN ('route_cooling','page_budget','invalid_response','http_408','source_check',
           'ReadTimeoutError','TimeoutError','ConnectTimeoutError','ConnectionResetError',
           'ConnectionError','NewConnectionError','NameResolutionError','ProtocolError','URLError'))""")

# Bound the shared lookback by jobs_collection_recent_idx. Group once, not one
# history scan per backlog job. A different tab is still an independent read.
JOINS = sql.SQL(""" LEFT JOIN targets pt ON jobs.job_type='timeline' AND pt.handle=jobs.payload->>'handle'
    LEFT JOIN posts pp ON jobs.job_type='status' AND pp.post_id=jobs.payload->>'id'
    LEFT JOIN source_progress pc ON jobs.job_type='status'
        AND pc.scope=coalesce(jobs.payload->>'scope',jobs.job_id::text)||':fxembed'
    CROSS JOIN LATERAL (SELECT
        jobs.payload->'pool' AS saved,
        coalesce(jobs.payload->>'profileRoute','replies') AS route,
        CASE WHEN jobs.job_type='status' THEN 'status'
             WHEN pt.user_id IS NULL THEN 'profile' ELSE 'listing' END AS stage,
        CASE WHEN jobs.job_type='timeline' THEN pt.user_id
             ELSE coalesce(pp.author_user_id,jobs.payload->>'userId',jobs.payload->>'checkpointOwner',
                 jobs.payload->>'replyOwnerId') END AS uid,
        coalesce(jobs.payload->>'handle',jobs.payload->>'replyHandle') AS handle) subject
    LEFT JOIN recent ON recent.kind=jobs.job_type
        AND recent.subject_key=CASE WHEN jobs.job_type='status' THEN jobs.payload->>'id'
                                   ELSE coalesce('uid:'||pt.user_id,pt.handle) END""")

# A plain aggregated join can be rescanned for every eligible timeline.
RECENT = sql.SQL("""recent AS MATERIALIZED (
        SELECT j.job_type AS kind,
            CASE WHEN j.job_type='status' THEN j.payload->>'id'
                 ELSE coalesce('uid:'||coalesce(j.payload->>'anchorUserId',j.payload->>'userId',rt.user_id),
                               j.payload->>'handle') END AS subject_key,
            bool_or(j.payload->'pool' ? 'status') AS did_status,
            bool_or(j.payload->'pool' ? 'profile') AS did_profile,
            array_agg(coalesce(j.payload->'pool'->>'route',j.payload->>'profileRoute','replies'))
                FILTER (WHERE j.payload->'pool' ?| ARRAY['listing','next']) AS checked_tabs,
            array_agg(coalesce(j.payload->'pool'->>'route',j.payload->>'profileRoute','replies'))
                FILTER (WHERE j.payload->'pool' ?| ARRAY['paged','next']) AS paged_tabs
        FROM jobs j LEFT JOIN targets rt ON j.job_type='timeline' AND rt.handle=j.payload->>'handle'
        WHERE j.job_type IN ('timeline','status') AND j.payload->>'source'='fxembed'
            -- Bound candidates by the ten-minute window plus one 15-minute lease.
            -- Only legacy jobs without a pool metric use the shared update time.
            AND j.updated_at>now()-interval '25 minutes' AND j.payload ? 'pool'
            AND coalesce((SELECT s.last_at FROM queue_job_sources s
                          WHERE s.job_id=j.job_id AND s.source='pool'),j.updated_at)
                >now()-interval '10 minutes'
        GROUP BY 1,2
    ), """)

# A local transport backoff can use another endpoint. Explicit provider waits
# and target holds are applied by the shared claim query before leasing.
# Uncorrelated membership checks let PostgreSQL hash the denied IDs and
# handles once. A first lookup can have only a handle, or just a post ID.
ELIGIBLE = sql.SQL(""" AND (jobs.state='ready' OR jobs.lease_until<now())
    AND CASE WHEN subject.saved->>'retryAt' ~ '^[0-9]{1,12}([.][0-9]{1,9})?$'
             THEN (subject.saved->>'retryAt')::numeric<=extract(epoch FROM now()) ELSE true END
    AND NOT coalesce(
        jobs.payload->'publicHandoff'->>'job'=jobs.job_id::text
        AND jobs.payload->'publicHandoff'->>'lease'=jobs.lease_token::text
        AND jobs.payload->'publicHandoff'->'failed'='null'::jsonb, false)
    AND (jobs.run_after<=now() OR jobs.last_error_code ~ '^http_5[0-9]{2}$'
        OR jobs.last_error_code IN ('route_cooling','http_408','ReadTimeoutError','TimeoutError','ConnectTimeoutError',
            'ConnectionResetError','ConnectionError','NewConnectionError','NameResolutionError',
            'ProtocolError','URLError'))
    AND CASE
        WHEN subject.saved ? 'next' THEN
            subject.stage='listing' AND NOT subject.saved ? 'listing'
            AND subject.saved->>'route'=subject.route AND subject.saved->'uid'=to_jsonb(pt.user_id)
            AND jsonb_typeof(subject.saved->'next')='string'
            AND length(subject.saved->>'next') BETWEEN 51 AND 6003
            AND subject.saved->>'next' ~ '^p1[.][A-Za-z0-9_-]+$'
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
         AND recent.did_status IS NOT TRUE AND pc.cursor IS NULL AND coalesce(pc.pages,0)=0
         AND pc.endpoint IS NULL AND jobs.payload->>'mirrorCursor' IS DISTINCT FROM 'true'
         AND NOT jobs.payload ?| ARRAY['cursor','mirrorIssuer','replyTraversal']
         AND coalesce(pp.availability,'unknown') IN ('unknown','available')
         AND NOT EXISTS (SELECT FROM exclusions e WHERE e.post_id=jobs.payload->>'id')
         AND NOT public_post_locked(jobs.payload->>'id',subject.uid)
         AND NOT EXISTS (SELECT FROM remote_posts r WHERE r.post_id=jobs.payload->>'id' AND r.resolved_at IS NULL)
         AND NOT EXISTS (SELECT FROM targets t WHERE t.state='disabled' AND t.user_id=subject.uid)
         AND NOT EXISTS (SELECT FROM targets t WHERE t.state='disabled' AND t.handle=subject.handle)
         AND (NOT jobs.payload ? 'replyQueue' OR EXISTS (SELECT FROM public_reply_targets r
             WHERE r.post_id=pp.post_id AND r.user_id=jobs.payload->>'userId'
             AND r.handle=jobs.payload->>'replyHandle'))
         AND (NOT jobs.payload ? 'replyRechecks' OR (pp.selected_version_id IS NOT NULL
             AND NOT pp.is_stub AND pp.author_user_id=jobs.payload->>'replyOwnerId')))
    )""")

def eligible():
    if not articles_enabled():
        return ELIGIBLE + sql.SQL(" AND subject.route<>'articles'")
    # Never restart a healthy official traversal from the pool's first page.
    # CANDIDATES already limits error codes to recoverable failures and budgets.
    return ELIGIBLE + sql.SQL(""" AND (subject.route<>'articles' OR
        (subject.stage='listing' AND pt.capture_policy->'original' IS DISTINCT FROM 'false'::jsonb
         AND (subject.saved ? 'next' OR jobs.last_error_code<>'page_budget' OR NOT EXISTS (
             SELECT FROM source_progress ap
             WHERE ap.scope=coalesce(jobs.payload->>'scope',jobs.job_id::text)||':fxembed'
               AND (ap.pages>0 OR ap.cursor IS NOT NULL)))))""")


# Continue an active pool lease first, rotating among leases by the last update.
# Without a lease, due heads have a short lead over pages and future local retries.
RANK = sql.SQL("""CASE WHEN subject.saved ? 'next' AND
                       CASE WHEN subject.saved->>'holdUntil' ~ '^[0-9]{1,12}([.][0-9]{1,9})?$'
                            THEN (subject.saved->>'holdUntil')::numeric>extract(epoch FROM now())
                            ELSE false END THEN 0 ELSE 1 END,
                  CASE WHEN subject.saved ? 'next' THEN jobs.updated_at+interval '1 minute'
                       ELSE least(jobs.run_after,jobs.updated_at+interval '2 minutes') END,
                  CASE WHEN subject.stage='profile' THEN 0 ELSE 1 END,""")
