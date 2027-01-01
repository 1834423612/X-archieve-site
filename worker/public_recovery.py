"""Restore useful public checkpoints without creating another archive request."""

from psycopg import sql

from . import pool_client, pool_limits, public_sources, source_admission
from .ingest import FIRST_CAPTURE, guard
from .sources import secondary_origin


def conversation_wait(route="conversation"):
    """Earliest unpinned candidate. A reader needs both global and route capacity."""
    readers = public_sources.providers(route)
    if not readers:
        return sql.SQL("'infinity'::timestamptz")
    return sql.SQL("""(SELECT min(deadline) FROM (
        SELECT reader,max(retry_at) AS deadline
        FROM unnest({}::text[]) AS allowed(reader)
        JOIN provider_cooldowns c ON c.retry_at>now() AND
            (c.provider=reader OR (reader='fxembed_pool' AND c.provider=ANY({}::text[])))
        GROUP BY reader) blocked HAVING count(*)={})""").format(
        sql.Literal(readers), sql.Literal(list(pool_limits.keys(route))), sql.Literal(len(readers))
    )


# All repairs run under the scheduler's writer lock. The reply queue also
# rechecks its scope at request and commit time. A formerly public URL is
# insufficient if its owner, target or access status has since changed.
_PUBLIC_POST = sql.SQL("""
    NOT j.payload ?| ARRAY['privateUid','mark']
    AND NOT starts_with(j.dedupe_key,'enrich:')
    AND EXISTS (
        SELECT FROM posts root
        WHERE root.post_id=j.payload->>'id' AND NOT root.is_stub
          AND root.selected_version_id IS NOT NULL
          AND (NOT j.payload ? 'checkpointOwner' OR root.author_user_id=j.payload->>'checkpointOwner')
          AND NOT EXISTS (SELECT FROM targets WHERE user_id=root.author_user_id AND
              (state='disabled' OR (capture_policy->>'comments'='false'
               AND j.payload ?| ARRAY['replyRechecks','replyQueue','checkpointOwner'])))
          AND NOT EXISTS (SELECT FROM exclusions WHERE post_id=root.post_id)
          AND NOT public_post_locked(root.post_id,root.author_user_id)
          AND NOT EXISTS (SELECT FROM remote_posts WHERE post_id=root.post_id AND resolved_at IS NULL)
          AND NOT EXISTS (SELECT FROM remote_accounts WHERE user_id=root.author_user_id AND resolved_at IS NULL)
          AND (NOT j.payload ? 'replyQueue' OR EXISTS (
              SELECT FROM public_reply_targets r WHERE r.post_id=root.post_id
                AND r.handle=j.payload->>'replyHandle' AND r.user_id=j.payload->>'userId')))
    AND NOT EXISTS (
        SELECT FROM jobs n WHERE n.job_type='status' AND n.payload->>'id'=j.payload->>'id'
          AND (n.job_id>j.job_id OR (n.job_id<>j.job_id AND n.state IN ('ready','leased'))))
""")
_TIMELINE_SCOPE = sql.SQL("""
    EXISTS (
        SELECT FROM targets t WHERE t.source='fxembed' AND t.handle=j.payload->>'handle'
          AND t.user_id=j.payload->>'anchorUserId' AND {}
          AND NOT EXISTS (SELECT FROM protected_authors WHERE user_id=t.user_id)
          AND NOT EXISTS (SELECT FROM remote_accounts WHERE resolved_at IS NULL
              AND (user_id=t.user_id OR handle=t.handle))
          AND NOT EXISTS (SELECT FROM exclusions WHERE post_id=j.payload->>'anchorPostId'))
""")
_PUBLIC_TIMELINE = _TIMELINE_SCOPE.format(sql.SQL("t.state IN ('waiting','syncing','ready')"))


# A successful pool response containing restricted material used to pause the
# whole job as http_403. Actual refusals and unrelated missing telemetry are
# not evidence of that bug. Before telemetry only public tab sweeps qualify.
_LEGACY_REVIEW = sql.SQL("""
    WITH due AS (
        SELECT j.job_id, public_job_owner(j.payload) AS owner,
               coalesce(j.payload->'pool',jsonb_build_object()) - 'holdUntil' AS saved
        FROM jobs j
        LEFT JOIN LATERAL (
            SELECT source,last_status,last_ok,last_route,last_at FROM queue_job_sources
            WHERE job_id=j.job_id ORDER BY last_at DESC, source='pool' LIMIT 1
        ) q ON true
        LEFT JOIN source_progress p ON p.scope=coalesce(j.payload->>'scope',j.job_id::text)||':fxembed'
        WHERE j.state='paused' AND j.last_error_code='http_403' AND j.payload->>'source'='fxembed'
          AND j.updated_at<timestamptz '2026-12-28 03:15:00+00'
          AND (NOT j.payload ? 'pool' OR jsonb_typeof(j.payload->'pool')='object')
          AND NOT starts_with(j.dedupe_key,'enrich:')
          AND NOT j.payload ?| ARRAY['legacyForbiddenReview','publicReview','privateUid','mark',
                                      'requiresLogin','loginRequired','anchorPostId','mergedInto']
          AND ((q.source='pool' AND q.last_status=200 AND NOT q.last_ok
                AND q.last_at BETWEEN j.updated_at-interval '1 minute' AND j.updated_at+interval '1 minute'
                AND q.last_route=CASE WHEN j.job_type='status' THEN 'conversation'
                                      ELSE coalesce(j.payload->>'profileRoute','replies') END)
            OR (q.source IS NULL AND j.updated_at<(SELECT min(last_at) FROM queue_job_sources)
                AND j.job_type='timeline' AND j.payload->>'backlog'='true'
                AND j.payload->>'recoveryRoute'=j.payload->>'profileRoute'
                AND j.payload->>'recoveryRoute' IN ('statuses','media')))
          AND NOT EXISTS (SELECT FROM protected_authors a
              WHERE a.handle=coalesce(j.payload->>'handle',j.payload->>'replyHandle'))
          AND ((j.job_type='timeline' AND {}
                AND coalesce(j.payload->>'userId',j.payload->>'anchorUserId')=j.payload->>'anchorUserId'
                AND coalesce(j.payload->>'checkpointOwner',j.payload->>'anchorUserId')=j.payload->>'anchorUserId'
                AND coalesce(j.payload->'pool'->>'uid',j.payload->>'anchorUserId')=j.payload->>'anchorUserId'
                AND NOT EXISTS (
                    SELECT FROM jobs n LEFT JOIN source_progress s
                      ON s.scope=coalesce(n.payload->>'scope',n.job_id::text)||':fxembed'
                    WHERE n.job_type='timeline' AND n.payload->>'source'='fxembed' AND n.job_id<>j.job_id
                      AND (n.state IN ('ready','leased') OR n.job_id>j.job_id OR n.last_error_code='manual_pause')
                      AND n.payload->>'anchorUserId'=j.payload->>'anchorUserId'
                      AND coalesce(n.payload->>'profileRoute','replies')=coalesce(j.payload->>'profileRoute','replies')
                      AND coalesce(n.payload->>'byHandle','false')=coalesce(j.payload->>'byHandle','false')
                      AND s.cursor IS NOT DISTINCT FROM p.cursor))
            OR (j.job_type='status' AND j.payload->>'replyQueue'='true' AND {}))
        FOR UPDATE OF j
    ), restored AS (
        UPDATE jobs j SET state='ready',attempts=0,last_error_code=NULL,updated_at=clock_timestamp(),
            payload=(j.payload-'publicHandoff') || jsonb_build_object(
                'legacyForbiddenReview',true,'checkpointOwner',due.owner,
                'pool',(due.saved-'listing') || CASE
                    WHEN j.job_type='status' THEN jsonb_build_object('status',true)
                    WHEN due.saved ? 'next' THEN jsonb_build_object('retryAt',
                        greatest(ceil(extract(epoch FROM now()))+300,
                            CASE WHEN due.saved->>'retryAt' ~ '^[0-9]{{1,12}}([.][0-9]{{1,9}})?$'
                                 THEN (due.saved->>'retryAt')::numeric END))
                    ELSE jsonb_build_object('listing',true,'paged',true) END)
        FROM due WHERE j.job_id=due.job_id
        RETURNING j.job_type,j.payload
    ), resumed AS (
        UPDATE targets t SET state='syncing' FROM restored r
        WHERE r.job_type='timeline' AND r.payload->>'backlog' IS DISTINCT FROM 'true'
          AND t.source='fxembed' AND t.state='paused' AND t.handle=r.payload->>'handle'
          AND t.user_id=r.payload->>'anchorUserId'
    )
    SELECT count(*) AS total FROM restored
""")


def resume_legacy_forbidden(db):
    """Run once during upgrade, under the archive lock. No source requests here.

    Only the latest foreground job may reopen its own paused target. Recheck
    background pages and comments against the resulting active public scopes.
    Keep provider deadlines and both cursors. Give anonymous readers a turn
    before the pool may retry its own continuation, never its rejected head.
    """
    foreground = sql.SQL("""
        j.payload->>'backlog' IS DISTINCT FROM 'true' AND {}
        AND NOT EXISTS (
            SELECT FROM jobs n WHERE n.job_type='timeline' AND n.payload->>'source'='fxembed'
              AND n.payload->>'handle'=j.payload->>'handle' AND n.payload->>'backlog' IS DISTINCT FROM 'true'
              AND n.job_id<>j.job_id AND (n.job_id>j.job_id OR n.state IN ('ready','leased')))
    """).format(_TIMELINE_SCOPE.format(sql.SQL("t.state='paused'")))
    backlog = sql.SQL("j.payload->>'backlog'='true' AND {}").format(_PUBLIC_TIMELINE)
    with db.transaction():
        guard(db)
        total = db.execute(_LEGACY_REVIEW.format(foreground, sql.SQL("false"))).fetchone()["total"]
        return total + db.execute(_LEGACY_REVIEW.format(backlog, _PUBLIC_POST)).fetchone()["total"]


# The global probe admits one owner at a time. Waiting for every job to
# accumulate five failures can freeze unrelated heads for hours. Retire
# only foreground ownership, never the continuation, budget or timestamp
# of the last committed page. This runs inside the scheduled writer fence.
_STALLED = sql.SQL("""
    WITH outages AS MATERIALIZED (
        SELECT source,route FROM timeline_health WHERE pagination
            AND level>=2 AND retry_at>now() AND NOT probing
    ), work AS MATERIALIZED (
        SELECT state, payload->>'handle' AS handle,
               payload->>'backlog'='true' AS history, payload->>'deferredRoute' AS deferred
        FROM jobs WHERE job_type='timeline' AND state IN ('ready','leased')
           AND EXISTS (SELECT FROM outages)
    ), solo AS MATERIALIZED (
        SELECT handle, array_agg(deferred) FILTER (WHERE deferred IS NOT NULL) AS deferred
        FROM work GROUP BY handle
        HAVING count(*) FILTER (WHERE state='leased' OR history IS NOT TRUE)=1
    ), candidates AS (
        SELECT jobs.job_id, t.handle, jobs.created_at
        FROM jobs
        JOIN outages h ON h.source={series} AND h.route=jobs.payload->>'profileRoute'
        JOIN solo ON solo.handle=jobs.payload->>'handle' AND (h.route=ANY(solo.deferred)) IS NOT TRUE
        JOIN targets t ON t.handle=jobs.payload->>'handle' AND t.state='syncing'
            AND t.user_id=jobs.payload->>'anchorUserId' AND cardinality(t.head_ids)>0
        JOIN source_progress p ON p.scope=coalesce(jobs.payload->>'scope',jobs.job_id::text)||':fxembed'
            AND p.cursor IS NOT NULL AND p.pages>0 AND p.state='in_progress'
            AND p.updated_at<=now()-interval '15 minutes'
        WHERE jobs.job_type='timeline' AND jobs.state='ready' AND jobs.priority>%s
          AND jobs.run_after<=now() AND jobs.attempts<jobs.max_attempts
          AND jobs.payload->>'source'='fxembed' AND jobs.payload ? 'headRoute'
          AND (jobs.last_error_code IS NULL OR jobs.last_error_code ~ '^http_5[0-9][0-9]$'
               OR jobs.last_error_code IN ('route_cooling','http_408','TimeoutError','ProtocolError',
                     'ConnectTimeoutError','ReadTimeoutError','ConnectionResetError','ConnectionError',
                     'NewConnectionError','NameResolutionError','URLError'))
          AND NOT jobs.payload ?| ARRAY['recoveryRoute','backlog','privateUid','anchorPostId','byHandle',
              'loginRequired','requiresLogin','publicReview','reviewParked','forceNext','sourceRefused']
          -- A parked, duplicate-only peer cannot advance this head.
          -- A usable continuation must stay on the current run.
          AND ((jobs.payload->'pool' ? 'next') IS NOT TRUE OR (
              p.pages=1 AND p.provider='fxembed' AND p.mode='timeline' AND p.target=t.handle
              AND p.endpoint='fxembed-v2-profile-'||h.route AND h.route IN ('replies','statuses')
              AND jobs.payload->>'headRoute'=h.route AND jobs.payload->'recent'='true'::jsonb
              AND jobs.payload->'matchedAnchors'='true'::jsonb
              AND jobs.payload->'pool'->'matchedOverlap'='true'::jsonb
              AND jobs.payload->'pool'->'standby'='true'::jsonb
              AND jobs.payload->'pool'->>'uid'=t.user_id AND jobs.payload->'pool'->>'route'=h.route))
          AND t.source='fxembed'
          AND (jobs.payload->>'userId' IS NULL OR jobs.payload->>'userId'=t.user_id)
          AND (jobs.payload->>'checkpointOwner' IS NULL OR jobs.payload->>'checkpointOwner'=t.user_id)
          AND NOT starts_with(jobs.dedupe_key,'enrich:') AND NOT jobs.payload ? 'mark'
          AND (t.user_id IN (SELECT user_id FROM protected_authors
                 UNION ALL SELECT user_id FROM remote_accounts WHERE resolved_at IS NULL
                 UNION ALL SELECT user_id FROM targets WHERE state='disabled')) IS NOT TRUE
          AND (t.handle IN (SELECT handle FROM protected_authors
                 UNION ALL SELECT handle FROM remote_accounts WHERE resolved_at IS NULL)) IS NOT TRUE
          AND public_hold_until(jobs.payload) IS NULL
          AND NOT EXISTS (SELECT FROM provider_cooldowns WHERE provider={issuer} AND retry_at>now())
        ORDER BY p.updated_at,jobs.job_id LIMIT 8 FOR UPDATE OF jobs,t SKIP LOCKED
    ), moved AS (
        UPDATE jobs j SET payload=j.payload||jsonb_build_object(
            'backlog',true,'deferredRoute',j.payload->>'profileRoute'),updated_at=now()
        FROM candidates c WHERE j.job_id=c.job_id RETURNING c.handle,c.created_at,j.job_id
    )
    UPDATE targets t SET state='waiting',
        next_sync=greatest(t.next_sync, m.created_at+make_interval(secs=>%s),
                           now()+make_interval(secs=>5+mod(m.job_id,90)::int))
    FROM moved m WHERE t.handle=m.handle
""")


def release_stalled_heads(db, sync_seconds):
    """Resume normal head checks without marking a partial archive complete."""
    return db.execute(_STALLED.format(
        issuer=source_admission.issuer_key(), series=source_admission.issuer_key(series=True),
    ), (FIRST_CAPTURE, sync_seconds))


def resume_posts_only(db):
    """Keep the job but park an old replies checkpoint if replies aren't requested."""
    # A detached head already has its own media sweep. A persistent outage
    # must not pin it to the with_replies endpoint. Keep the old scope in
    # source_progress for audit; neither reader may send that cursor to the
    # posts-only endpoint. A new listing is eligible at most once per job.
    db.execute(sql.SQL("""
        WITH eligible AS (
            SELECT j.job_id,j.payload->>'scope' AS prior
            FROM jobs j JOIN targets t ON t.handle=j.payload->>'handle'
                AND t.user_id=j.payload->>'anchorUserId'
            JOIN source_progress p ON p.scope=(j.payload->>'scope')||':fxembed'
                AND p.endpoint='fxembed-v2-profile-replies' AND p.cursor IS NOT NULL
                AND p.state='in_progress' AND p.pages>0 AND p.updated_at<now()-interval '15 minutes'
            WHERE EXISTS (SELECT FROM timeline_health WHERE source={series} AND route='replies'
                          AND pagination AND level>=2 AND retry_at>now() AND NOT probing)
              AND t.source='fxembed' AND t.state='waiting' AND t.capture_policy->'reply'='false'::jsonb
              AND (t.capture_policy->'original' IS DISTINCT FROM 'false'::jsonb
                   OR t.capture_policy->'repost' IS DISTINCT FROM 'false'::jsonb)
              AND j.job_type='timeline' AND j.state='ready' AND j.run_after<=now()
              AND j.attempts<j.max_attempts AND (j.last_error_code IS NULL OR j.last_error_code ~ '^http_5[0-9][0-9]$')
              AND j.payload @> '{{"source":"fxembed","headRoute":"replies","profileRoute":"replies",
                               "deferredRoute":"replies","backlog":true,"mediaSweepQueued":true,"recent":false}}'
              AND coalesce(j.payload->>'userId',t.user_id)=t.user_id
              AND coalesce(j.payload->>'checkpointOwner',t.user_id)=t.user_id
              AND NOT j.payload ?| ARRAY['repliesScope','recoveryRoute','privateUid','anchorPostId','mark','byHandle',
                  'sweepsQueued','loginRequired','requiresLogin','publicReview','reviewParked','forceNext',
                  'coverageReview','coverageFollowup','sourceRefused','retiredReason']
              AND NOT starts_with(j.dedupe_key,'enrich:') AND (j.payload->'pool' ? 'next') IS NOT TRUE
              AND public_hold_until(j.payload) IS NULL
              AND NOT EXISTS (SELECT FROM protected_authors WHERE user_id=t.user_id OR handle=t.handle)
              AND NOT EXISTS (SELECT FROM remote_accounts WHERE resolved_at IS NULL
                              AND (user_id=t.user_id OR handle=t.handle))
              AND NOT EXISTS (SELECT FROM source_progress WHERE scope=(j.payload->>'scope')||':posts:fxembed')
              AND NOT EXISTS (SELECT FROM jobs n WHERE n.job_type='timeline' AND n.job_id<>j.job_id
                    AND n.payload->>'source'='fxembed' AND n.payload->>'handle'=t.handle
                    AND ((n.job_id>j.job_id AND NOT n.payload ? 'recoveryRoute')
                         OR (n.payload->>'profileRoute'='statuses' AND
                            (n.state IN ('ready','leased') OR n.last_error_code='manual_pause'
                             OR n.created_at>=j.created_at))))
            ORDER BY p.updated_at,j.job_id LIMIT 4 FOR UPDATE OF j,t SKIP LOCKED
        )
        UPDATE jobs j SET updated_at=clock_timestamp(),
          payload=(j.payload-ARRAY['pageHistory','emptyPages','matchedAnchors','listedStatuses','recheckPartial',
                                    'readerIssuer','boundaryPair','boundaryTail','priorHead'])
            ||jsonb_build_object('scope',e.prior||':posts','repliesScope',e.prior,'profileRoute','statuses',
                                 'headRoute','statuses','deferredRoute','statuses','anchors',jsonb_build_array())
        FROM eligible e WHERE j.job_id=e.job_id
    """).format(series=source_admission.issuer_key("j", series=True)))


def reconcile_failed_listings(db):
    """Resolve already covered side jobs or let one healthy peer verify a stalled public walk."""
    # These are per-subject failures. A platform-wide outage is neither
    # necessary nor sufficient. Match the *last* issuer lease, including the
    # error, so an explicit wait, refusal or newer lease wins every race.
    return db.execute(sql.SQL("""
        WITH failed AS (
            SELECT j.job_id,j.xmin AS revision,j.state,j.payload,j.created_at,j.attempts,j.max_attempts,
                   j.last_error_code,j.payload->>'profileRoute' AS route,j.payload->'pool' AS saved,
                   {failed_series} AS failed_series, p.scope IS NULL AS untouched,
                   (p.pages=1 AND cardinality(t.head_ids)>0 AND
                      to_jsonb(t.head_ids)=j.payload->'listingHeads'->(j.payload->>'profileRoute')) AS same_head,
                   p.scope IS NOT NULL AND j.payload->'pageHistory'->>-1 IS NULL AS empty_head,
                   -- A posts-only timer can fall back to the richer listing
                   -- when statuses is unavailable. A complete independent
                   -- statuses sweep can then cover precisely what was asked.
                   CASE WHEN j.payload->>'profileRoute'='replies' AND t.capture_policy->'reply'='false'::jsonb
                        THEN 'statuses' ELSE j.payload->>'profileRoute' END AS required_route
            FROM jobs j
            JOIN targets t ON t.handle=j.payload->>'handle' AND t.user_id=j.payload->>'anchorUserId'
            LEFT JOIN source_progress p ON p.scope=(j.payload->>'scope')||':fxembed'
            WHERE j.state IN ('ready','dead_letter') AND j.job_type='timeline' AND j.attempts>0
              AND j.parent_job_id IS NULL AND j.payload->>'source'='fxembed'
              AND j.payload->>'scope'=j.dedupe_key AND NOT starts_with(j.dedupe_key,'enrich:')
              AND j.payload->>'profileRoute' IN ('statuses','replies','media')
              AND {fenced_failure}
              AND (j.last_error_code ~ '^http_5[0-9][0-9]$' OR j.last_error_code IN (
                  'http_408','ReadTimeoutError','TimeoutError','ConnectTimeoutError','ConnectionResetError',
                  'ConnectionError','NewConnectionError','NameResolutionError','ProtocolError','URLError'))
              AND public_hold_until(j.payload) IS NULL AND NOT j.payload ?| ARRAY[
                 'privateUid','mark','requiresLogin','loginRequired','anchorPostId','reviewParked','sourceRefused',
                 'coverageFollowup','byHandle','forceNext','mergedInto','window','cursor','resumedCheckpoint']
              AND coalesce(j.payload->>'userId',t.user_id)=t.user_id
              AND coalesce(j.payload->>'checkpointOwner',t.user_id)=t.user_id
              AND t.source='fxembed' AND t.state IN ('waiting','ready','syncing')
              AND (j.payload->>'profileRoute'<>'replies' OR t.capture_policy->>'reply' IS DISTINCT FROM 'false'
                   OR (t.capture_policy->'repost'='false'::jsonb
                       AND t.capture_policy->'original' IS DISTINCT FROM 'false'::jsonb
                       AND j.payload->'backlog'='true'::jsonb AND j.payload->'recent'='false'::jsonb
                       AND j.payload->'sweepsQueued'='true'::jsonb AND p.state='partial_scan'))
              AND NOT EXISTS (SELECT FROM protected_authors WHERE user_id=t.user_id OR handle=t.handle)
              AND NOT EXISTS (SELECT FROM remote_accounts WHERE resolved_at IS NULL
                                  AND (user_id=t.user_id OR handle=t.handle))
              AND (NOT j.payload ? 'publicReview' OR (
                  j.payload->'publicReview'->>'job'=j.job_id::text
                  AND j.payload->'publicReview'->'tried'=jsonb_build_array(j.payload->'publicHandoff'->>'failed')
                  AND j.payload->'publicReview'->'denied'=jsonb_build_array(j.payload->'publicHandoff'->>'failed')
                  AND jsonb_typeof(j.payload->'publicReview'->'attempt')='number'
                  AND j.payload->'publicReview'->'attempt'<to_jsonb(j.attempts)
                  AND jsonb_typeof(j.payload->'publicReview'->'until')='number'
                  AND j.payload->'publicReview'->'until'<to_jsonb(extract(epoch FROM now()))))
              AND (j.payload->'pool' ?| ARRAY['next','retryAt','holdUntil','failures']) IS NOT TRUE
              AND ((j.payload->'pool' ? 'standby') IS NOT TRUE OR j.payload->'pool'->>'issue'='pool_mixed')
              AND (NOT j.payload ? 'pool' OR (j.payload->'pool'->>'uid'=t.user_id
                   AND (j.payload->'pool'->>'route'=j.payload->>'profileRoute' OR (
                       -- The peer read the requested posts before this timer
                       -- fell back to replies. Only a matching completed
                       -- sweep below may retire the failed fallback.
                       j.payload->>'profileRoute'='replies' AND t.capture_policy->'reply'='false'::jsonb
                       AND j.payload->'pool' @> '{{"route":"statuses","paged":true,"listing":true,"outcome":"end"}}'::jsonb
                       AND NOT j.payload->'pool' ?| ARRAY['issue','priorPages','standby']
                       AND j.payload->'pool'->>'pages' IN ('2','3')
                       AND j.payload->'pool'->>'terminalHead' IS NOT NULL))))
              AND ((j.payload->>'recoveryRoute'=j.payload->>'profileRoute'
                    AND j.payload->>'profileRoute' IN ('statuses','media')
                    AND j.payload->'backlog'='true'::jsonb AND j.payload->>'recent' IS DISTINCT FROM 'true') OR
                   (NOT j.payload ? 'recoveryRoute' AND j.payload->>'headRoute'=j.payload->>'profileRoute'
                    AND j.payload->'listedStatuses'='true'::jsonb AND p.scope IS NOT NULL
                    AND (j.payload->'backlog'='true'::jsonb OR
                         (p.state='in_progress' AND t.state='syncing' AND j.payload->>'userId'=t.user_id))))
              AND (p.scope IS NULL OR (p.provider='fxembed' AND p.mode='timeline' AND p.target=t.handle
                   AND p.endpoint='fxembed-v2-profile-'||(j.payload->>'profileRoute')
                   AND p.state IN ('in_progress','partial_scan') AND p.pages>0 AND p.cursor IS NOT NULL
                   AND (j.payload->'pageHistory'->>-1 IS NOT NULL OR (
                       -- A scheduled public head returned no events and then lost
                       -- its continuation. This is NOT a complete account scan.
                       j.state='ready' AND j.attempts>=5 AND t.state='waiting' AND t.next_sync>now()
                       AND t.last_success<j.created_at AND t.capture_policy->>'scheduled' IS DISTINCT FROM 'false'
                       AND t.capture_policy->>'reply' IS DISTINCT FROM 'false'
                       AND cardinality(t.head_ids)>0 AND to_jsonb(t.head_ids)=j.payload->'listingHeads'->'media'
                       AND j.payload @> '{{"profileRoute":"replies","recent":false,"anchors":[],"emptyPages":1,
                           "awaitingHead":true,"backlog":true,"sweepsQueued":true,
                           "pool":{{"pages":2,"listing":true,"paged":true,"outcome":"replayed","added":0}}}}'::jsonb
                       AND NOT j.payload ?| ARRAY['recoveryRoute','coverageReview','publicReview','pageHistory','recheckedPool']
                       AND NOT (j.payload->'pool' ?| ARRAY['issue','priorPages'])
                       AND p.state='partial_scan' AND p.pages=1 AND p.observed_from IS NULL AND p.observed_until IS NULL
                   ))))
              AND (j.attempts>=2 OR EXISTS (
                  SELECT FROM timeline_health h WHERE h.source={failed_series} AND h.route=j.payload->>'profileRoute'
                    AND h.pagination=(p.cursor IS NOT NULL) AND h.level>=2 AND h.retry_at>now() AND NOT h.probing))
        ), candidates AS (
            SELECT f.job_id,f.revision,f.saved,proof.keeper,f.empty_head,
                   (f.payload->>'scope')||':fxembed' AS scope FROM failed f
            LEFT JOIN LATERAL (
                -- Only a complete sweep covers its own scope. A blank replies
                -- head needs BOTH exact side jobs, and is still partial.
                SELECT max(confirmed.job_id) AS keeper
                FROM unnest(CASE WHEN f.empty_head THEN ARRAY['statuses','media']
                                 ELSE ARRAY[f.required_route] END) needed(route)
                JOIN LATERAL (
                    SELECT n.job_id FROM jobs n
                    JOIN source_progress s ON s.scope=(n.payload->>'scope')||':fxembed'
                    WHERE (f.untouched OR ((f.empty_head OR f.route<>f.required_route)
                           AND n.dedupe_key=(f.payload->>'scope')||':sweep:'||needed.route))
                      AND n.job_type='timeline' AND n.state='succeeded'
                      AND n.job_id>f.job_id AND n.created_at>=f.created_at AND n.parent_job_id IS NULL
                      AND n.payload->>'handle'=f.payload->>'handle' AND n.payload->>'source'='fxembed'
                      AND n.payload->>'anchorUserId'=f.payload->>'anchorUserId'
                      AND coalesce(n.payload->>'userId',n.payload->>'anchorUserId')=f.payload->>'anchorUserId'
                      AND n.payload->>'scope'=n.dedupe_key AND NOT starts_with(n.dedupe_key,'enrich:')
                      AND n.payload->>'recoveryRoute'=needed.route AND n.payload->>'profileRoute'=needed.route
                      AND (f.saved IS NULL OR f.saved->>'route'=f.route OR (
                          f.route<>f.required_route AND needed.route=f.saved->>'route'
                          AND n.payload->'pageHistory'->>0=f.saved->>'terminalHead'))
                      AND n.payload->'backlog'='true'::jsonb AND n.payload->>'recent' IS DISTINCT FROM 'true'
                      AND NOT n.payload ?| ARRAY['mark','privateUid','requiresLogin','loginRequired',
                                                 'anchorPostId','byHandle','window','cursor','resumedCheckpoint','retiredReason']
                      AND s.mode='timeline' AND s.provider='fxembed' AND s.target=n.payload->>'handle'
                      AND s.endpoint='fxembed-v2-profile-'||needed.route AND s.state='endpoint_exhausted'
                      AND s.cursor IS NULL AND s.pages>0 AND s.updated_at>=n.created_at
                    ORDER BY n.job_id DESC LIMIT 1
                ) confirmed ON true
                HAVING count(*)=CASE WHEN f.empty_head THEN 2 ELSE 1 END
            ) proof ON true
            LEFT JOIN queue_job_sources q ON q.job_id=f.job_id AND q.source='pool' AND q.last_route=f.route
            WHERE (proof.keeper IS NOT NULL AND (NOT f.empty_head OR (
                   q.last_ok AND q.last_status=200 AND q.last_at>=f.created_at
                   AND q.requests=2 AND q.saved_pages=2 AND q.measured_pages=2 AND q.empty_pages=2
                   AND q.failed=0 AND q.limited=0 AND q.added=0 AND q.excluded_posts=0 AND q.duplicate_posts=0
            ))) OR (NOT f.empty_head AND
                {enabled} AND f.required_route=f.route
                AND f.state='ready' AND f.attempts<f.max_attempts AND NOT f.payload ? 'recheckedPool'
                AND f.saved->'listing'='true'::jsonb AND f.saved->'paged'='true'::jsonb
                AND f.saved->>'pages' ~ '^[1-9][0-9]{{0,6}}$'
                AND coalesce(f.saved->>'priorPages','0') ~ '^[0-9]{{1,8}}$'
                AND coalesce(f.saved->>'added','0') ~ '^[0-9]{{1,16}}$'
                AND q.last_status=200 AND q.saved_pages>0
                -- A timer can exhaust all five retries before the ten-minute
                -- legacy delay. Two failed issuer reads on this same listing
                -- justify ONE fresh peer walk, never credit from row counts.
                AND (q.last_at<now()-interval '10 minutes' OR (
                    f.same_head AND f.attempts>=2 AND f.route IN ('replies','statuses')
                    AND f.payload @> '{{"recent":true,"anchors":[],"matchedAnchors":true}}'::jsonb
                    AND NOT f.payload ?| ARRAY['backlog','publicReview','recoveryRoute','coverageReview']
                    AND f.saved @> '{{"pages":2,"outcome":"known","added":0}}'::jsonb
                    AND NOT f.saved ?| ARRAY['issue','priorPages']
                    AND q.last_ok AND q.requests=2 AND q.measured_pages=2 AND q.saved_pages=2
                    AND q.failed=0 AND q.limited=0 AND q.empty_pages=0 AND q.added=0
                    AND q.excluded_posts=0 AND q.duplicate_posts>0 AND q.last_at<now()-interval '45 seconds'
                    AND EXISTS (SELECT FROM queue_job_sources issuer
                        WHERE issuer.job_id=f.job_id AND issuer.source=f.failed_series AND issuer.last_route=f.route
                          AND issuer.failed>=2 AND NOT issuer.last_ok AND issuer.last_status BETWEEN 500 AND 599
                          AND 'http_'||issuer.last_status=f.last_error_code AND issuer.last_at>=q.last_at)
                ))
                -- A bare legacy marker and two known pages lack a terminal proof.
                -- A sanitized nested quote also merits a single independent recheck.
                AND ((q.last_ok AND NOT f.saved ? 'issue' AND (NOT f.saved ? 'outcome'
                      -- Older readers dropped the first page fingerprint on
                      -- a final empty page. Reopen that peer exactly once;
                      -- only a new walk can prove the original checkpoint.
                      OR (f.same_head AND (
                             (f.saved->>'outcome'='end' AND f.saved->>'pages'='2' AND q.requests=2)
                             OR (f.saved->>'outcome'='replayed' AND f.saved->>'pages'='3' AND q.requests=3))
                          AND f.route IN ('replies','statuses') AND NOT f.saved ? 'priorPages'
                          AND f.payload @> '{{"recent":true,"anchors":[],"matchedAnchors":true}}'::jsonb
                          AND NOT f.payload ?| ARRAY['publicReview','recoveryRoute','coverageReview']
                          AND q.measured_pages=q.requests AND q.saved_pages=q.requests AND q.empty_pages=q.requests-1
                          AND q.failed=0 AND q.limited=0 AND q.added=0 AND q.duplicate_posts>0 AND q.excluded_posts=0)
                      -- On older runs an end marker could outlive all page
                      -- evidence. This permits ONE bounded recheck, never a
                      -- success based on counters or age alone.
                      OR (NOT f.untouched AND f.attempts>=5 AND f.route IN ('replies','statuses')
                          AND f.saved->>'outcome'='end' AND NOT f.saved ? 'priorPages'
                          AND f.payload->>'coverageCheck' IN ('media_only','posts_only')
                          AND f.payload @> '{{"backlog":true,"recent":false,"sweepsQueued":true}}'::jsonb
                          AND NOT f.payload ?| ARRAY['publicReview','recoveryRoute','coverageReview']
                          AND f.saved->>'pages'=q.requests::text AND q.requests BETWEEN 3 AND 62
                          AND f.saved->>'added'=q.added::text AND q.added>0 AND q.duplicate_posts>0
                          AND q.measured_pages=q.requests AND q.saved_pages=q.requests AND q.empty_pages<=1
                          AND q.failed=0 AND q.limited=0 AND q.excluded_posts=0
                          AND EXISTS (SELECT FROM queue_job_sources issuer
                              WHERE issuer.job_id=f.job_id AND issuer.source=f.failed_series AND issuer.last_route=f.route
                                AND issuer.failed>=5 AND NOT issuer.last_ok AND issuer.last_status BETWEEN 500 AND 599
                                AND 'http_'||issuer.last_status=f.last_error_code AND issuer.last_at>=q.last_at))
                      OR (NOT f.untouched AND f.saved->>'outcome'='known' AND f.saved->>'pages'='2'
                          AND (f.payload->>'recent' IS DISTINCT FROM 'true' OR
                               (f.payload->>'matchedAnchors'='true' AND f.payload->'anchors'='[]'::jsonb
                                AND f.payload->'listingHeads'->f.route->>0 IS NOT NULL)))))
                    OR (NOT q.last_ok AND f.saved->>'issue'='pool_mixed'
                        AND coalesce(f.saved->>'outcome','interrupted')='interrupted'))
                AND NOT EXISTS (SELECT FROM provider_cooldowns WHERE provider='fxembed_pool' AND retry_at>now())
                AND {admitted})
        ), repair AS (
            -- A concurrent claim or policy edit must not be replaced by a stale repair.
            SELECT c.* FROM candidates c JOIN jobs j USING(job_id) WHERE j.xmin=c.revision
            ORDER BY c.job_id LIMIT 3 FOR UPDATE OF j SKIP LOCKED
        ), partial AS (
            -- Preserve the cursor, original handoff error, last full success
            -- and next scheduled check. A blank peer does not prove deletion.
            UPDATE source_progress p SET state='posts_only',updated_at=clock_timestamp()
            FROM repair r WHERE r.empty_head AND p.scope=r.scope AND p.state='partial_scan'
            RETURNING r.job_id
        )
        UPDATE jobs j SET updated_at=clock_timestamp(),
            state=CASE WHEN r.empty_head THEN 'succeeded' WHEN r.keeper IS NOT NULL THEN 'paused' ELSE j.state END,
            last_error_code=CASE WHEN r.empty_head THEN NULL
                                 WHEN r.keeper IS NOT NULL THEN 'merged_sweep' ELSE j.last_error_code END,
            payload=CASE WHEN r.empty_head THEN j.payload||'{{"coverageReview":{{"source":"pool","route":"replies",
                            "outcome":"inconclusive","added":0}}}}'::jsonb
                     WHEN r.keeper IS NOT NULL THEN j.payload||jsonb_build_object('mergedInto',r.keeper)
                     ELSE (j.payload-'publicReview')||jsonb_build_object(
                        'recheckedPool',true,'pool',jsonb_build_object('uid',r.saved->>'uid','route',r.saved->>'route',
                        'priorPages',coalesce((r.saved->>'priorPages')::int,0)+(r.saved->>'pages')::int,
                        'added',coalesce((r.saved->>'added')::bigint,0))
                        || CASE WHEN r.saved->>'outcome'='end' AND (r.saved->>'pages')::int>=3
                                THEN jsonb_build_object('verifyLimit',least(64,(r.saved->>'pages')::int+2))
                                ELSE '{{}}'::jsonb END) END
        FROM repair r WHERE r.job_id=j.job_id AND (NOT r.empty_head OR r.job_id IN (SELECT job_id FROM partial))
    """).format(
        enabled=sql.Literal(pool_client.enabled()), admitted=sql.SQL(pool_limits.admitted("f.route")),
        fenced_failure=source_admission.failed_here("j", unpinned=sql.SQL("p.scope IS NULL")),
        failed_series=source_admission.health_series(sql.SQL("j.payload->'publicHandoff'->>'failed'")),
    ))


def resume_legacy_listings(db):
    """Give old, ambiguous end markers one bounded review during a persistent outage."""
    if not pool_client.enabled():
        return
    # Older jobs retained neither an end reason nor overlap proof. Never
    # guess from a page count. Only a successful, quiet public walk with
    # a comparable issuer page can benefit. Keep all retry/owner fences.
    return db.execute(sql.SQL("""
        WITH repair AS (
            SELECT j.job_id, j.payload->'pool' AS saved
            FROM jobs j
            JOIN timeline_health h ON h.source={series} AND h.route=j.payload->>'profileRoute'
                AND h.pagination AND h.level>=2 AND h.retry_at>now() AND NOT h.probing
            JOIN source_progress p ON p.scope=(j.payload->>'scope')||':fxembed'
                AND p.provider='fxembed' AND p.mode='timeline' AND p.target=j.payload->>'handle'
                AND p.endpoint='fxembed-v2-profile-'||h.route AND p.state='in_progress'
                AND p.cursor IS NOT NULL AND p.pages>0 AND p.updated_at<now()-interval '5 minutes'
            JOIN queue_job_sources q ON q.job_id=j.job_id AND q.source='pool' AND q.last_route=h.route
                AND q.last_status=200 AND q.last_ok AND q.last_at<now()-interval '10 minutes'
            WHERE j.state='ready' AND j.job_type='timeline' AND j.run_after<=now()
              AND j.attempts<j.max_attempts AND j.payload->>'source'='fxembed'
              AND h.route IN ('replies','statuses','media')
              AND j.payload->'pageHistory'->>-1 IS NOT NULL
              AND j.payload->'pool'->>'uid'=j.payload->>'anchorUserId'
              AND j.payload->'pool'->>'route'=h.route
              AND j.payload->'pool'->'listing'='true'::jsonb
              AND coalesce(j.payload->>'recoveryRoute', j.payload->>'headRoute')=h.route
              AND ((q.saved_pages>0 AND j.payload->'pool'->'paged'='true'::jsonb
                        AND j.payload->'pool'->>'pages' ~ '^[1-9][0-9]{{0,6}}$'
                        AND (j.payload->'backlog'='true'::jsonb AND NOT j.payload->'pool' ? 'outcome'
                             OR (j.payload->'pool'->>'outcome'='unconfirmed' AND h.route IN ('replies','statuses')
                                 AND p.pages=1 AND q.saved_pages=2 AND j.payload->'pool'->>'pages'='2'
                                 AND j.payload->'recent'='true'::jsonb AND j.payload->'matchedAnchors'='true'::jsonb
                                 AND j.payload->'anchors'='[]'::jsonb AND j.payload->>'headRoute'=h.route
                                 AND j.payload->>'userId'=j.payload->>'anchorUserId'
                                 AND NOT j.payload ? 'recoveryRoute')))
                   -- A legacy optional probe saved only the check, never a
                   -- cursor. Re-prove a stalled matched head in two pages.
                   OR (q.saved_pages=0 AND q.requests=1 AND h.route='replies' AND p.pages=1
                       AND j.last_error_code ~ '^http_5[0-9][0-9]$' AND j.attempts>=2
                       AND j.payload->'pool'=jsonb_build_object('uid',j.payload->>'anchorUserId',
                                                                'route',h.route,'listing',true)
                       AND j.payload->'coverageReview' @> '{{"source":"pool","route":"replies","outcome":"verified"}}'
                       AND j.payload->'recent'='true'::jsonb AND j.payload->'matchedAnchors'='true'::jsonb
                       AND j.payload->'anchors'='[]'::jsonb AND j.payload->'listedStatuses'='true'::jsonb
                       AND j.payload->>'userId'=j.payload->>'anchorUserId'
                       AND j.payload->'listingHeads'->h.route->>0 IS NOT NULL
                       AND NOT j.payload ?| ARRAY['backlog','recoveryRoute']))
              AND NOT j.payload->'pool' ?| ARRAY['issue','next','retryAt','holdUntil','failures']
              AND (j.last_error_code IS NULL OR j.last_error_code ~ '^http_5[0-9][0-9]$'
                   OR j.last_error_code='route_cooling')
              AND (NOT j.payload ? 'publicHandoff' OR j.payload->'publicHandoff'->>'failed'={issuer})
              AND public_hold_until(j.payload) IS NULL AND NOT starts_with(j.dedupe_key,'enrich:')
              AND NOT j.payload ?| ARRAY['recheckedPool','privateUid','anchorPostId','mark','byHandle','forceNext',
                  'loginRequired','requiresLogin','publicReview','reviewParked','sourceRefused','coverageFollowup']
              AND {} AND NOT EXISTS (SELECT FROM protected_authors WHERE handle=j.payload->>'handle')
              AND NOT EXISTS (SELECT FROM provider_cooldowns WHERE provider='fxembed_pool' AND retry_at>now())
              AND {}
            ORDER BY p.updated_at, j.job_id LIMIT 3 FOR UPDATE OF j SKIP LOCKED
        )
        UPDATE jobs j SET updated_at=clock_timestamp(),payload=j.payload||jsonb_build_object(
            'recheckedPool',true, 'pool',jsonb_build_object('uid',r.saved->>'uid','route',r.saved->>'route') ||
            CASE WHEN r.saved ? 'pages' THEN jsonb_build_object(
                'priorPages', coalesce((r.saved->>'priorPages')::int,0)+(r.saved->>'pages')::int,
                'added', coalesce((r.saved->>'added')::bigint,0))
            ELSE jsonb_build_object('verifyLimit',2) END)
        FROM repair r WHERE r.job_id=j.job_id
    """).format(_PUBLIC_TIMELINE, sql.SQL(pool_limits.admitted("h.route")),
                issuer=source_admission.issuer_key("j"), series=source_admission.issuer_key("j", series=True)))


def resume_checkpoints(db):
    """Restore old page limits and give a stalled cursor one delayed probe."""
    db.execute(
        sql.SQL("""
        WITH due AS (
            SELECT j.job_id, CASE WHEN j.job_type='status' THEN
                        (SELECT author_user_id FROM posts WHERE post_id=j.payload->>'id')
                    ELSE j.payload->>'anchorUserId' END AS owner
            FROM jobs j
            JOIN source_progress p ON p.scope=coalesce(j.payload->>'scope',j.job_id::text)||':fxembed'
            WHERE j.state='paused' AND j.payload->>'source'='fxembed' AND j.run_after<=now()
              AND (j.last_error_code='page_budget' OR
                   (j.last_error_code IN ('repeated_page','repeated_cursor','invalid_cursor')
                    AND NOT j.payload ? 'cursorProbe'))
              AND public_hold_until(j.payload) IS NULL
              AND (NOT EXISTS (SELECT FROM provider_cooldowns WHERE retry_at>now()
                  AND provider=CASE WHEN {mirror_enabled} AND j.job_type='status' AND j.payload->>'mirrorCursor'='true'
                      AND p.cursor IS NOT NULL THEN 'fxembed_mirror' ELSE 'fxembed' END)
                  OR (j.last_error_code='page_budget'
                      AND NOT j.payload ?| ARRAY['anchorPostId','loginRequired','requiresLogin','reviewParked','replyCheck']
                      AND ((j.job_type='timeline' AND j.payload->>'profileRoute' IN ('replies','statuses','media')
                            AND ({all_wait}))
                        OR ({pool_enabled} AND (j.job_type='status' AND p.endpoint='fxembed-v2-conversation'
                               OR ({pool_articles} AND j.job_type='timeline' AND j.payload->>'profileRoute'='articles'))
                            AND NOT EXISTS (SELECT FROM provider_cooldowns
                                WHERE provider='fxembed_pool' AND retry_at>now())))))
              AND ((j.job_type='timeline' AND j.payload->>'backlog'='true' AND p.cursor IS NOT NULL
                    AND {}
                    AND NOT EXISTS (
                        SELECT FROM jobs n JOIN source_progress s
                          ON s.scope=coalesce(n.payload->>'scope',n.job_id::text)||':fxembed'
                        WHERE n.job_type='timeline' AND n.payload->>'anchorUserId'=j.payload->>'anchorUserId'
                          AND n.payload->>'source'='fxembed' AND n.job_id<>j.job_id
                          AND n.payload->>'profileRoute'=j.payload->>'profileRoute'
                          AND coalesce(n.payload->>'byHandle','false')=coalesce(j.payload->>'byHandle','false')
                          AND s.cursor=p.cursor AND (n.state IN ('ready','leased') OR n.job_id>j.job_id)))
                OR (j.job_type='status' AND (p.cursor IS NOT NULL OR
                       (j.last_error_code='page_budget' AND j.payload->>'ranking'='recency'))
                    AND {}))
            ORDER BY j.run_after,j.job_id LIMIT 1 FOR UPDATE OF j SKIP LOCKED
        )
        UPDATE jobs j SET state='ready',attempts=0,
            payload=j.payload || jsonb_build_object('checkpointOwner',due.owner)
                    || CASE WHEN j.last_error_code='page_budget' THEN jsonb_build_object()
                            ELSE jsonb_build_object('cursorProbe',true) END,
            run_after=greatest(j.run_after,j.updated_at+CASE WHEN j.last_error_code='page_budget'
                THEN interval '1 minute' ELSE interval '30 minutes' END),
            updated_at=clock_timestamp()
        FROM due WHERE j.job_id=due.job_id
        """).format(
            _PUBLIC_TIMELINE, _PUBLIC_POST, mirror_enabled=sql.Literal(bool(secondary_origin())),
            all_wait=sql.SQL(" OR ").join(
                sql.SQL("(j.payload->>'profileRoute'={} AND {} IS NULL)").format(sql.Literal(route), conversation_wait(route))
                for route in ("replies", "statuses", "media")
            ), pool_enabled=sql.Literal(pool_client.enabled()),
            pool_articles=sql.Literal(pool_client.listing_allowed("articles")),
        )
    )


def still_public(db, job_id, *, timeline=False):
    """Verify an automatic repair again before I/O and before writing it."""
    return (
        db.execute(
            sql.SQL("SELECT FROM jobs j WHERE j.job_id=%s AND {}").format(
                _PUBLIC_TIMELINE if timeline else _PUBLIC_POST
            ),
            (job_id,),
        ).fetchone()
        is not None
    )


def resume_missing_reply(db):
    """One bounded root check for a pre-upgrade failure after a saved page."""
    db.execute(
        sql.SQL("""WITH due AS (
            SELECT j.job_id FROM jobs j
            JOIN source_progress p ON p.scope=coalesce(j.payload->>'scope',j.job_id::text)||':fxembed'
            WHERE j.job_type IN ('timeline','status') AND j.job_type='status'
              AND j.payload->>'source'='fxembed' AND j.state IN ('paused','dead_letter')
              AND j.attempts>0 AND j.run_after<=now()
              AND j.last_error_code IN ('http_404','http_410','missing_replies','status_unavailable')
              AND j.payload ?| ARRAY['replyQueue','replyRechecks']
              AND NOT j.payload ?| ARRAY['replyCheck','sourceRefused','loginRequired','requiresLogin']
              AND p.mode='status' AND p.provider='fxembed' AND p.target=j.payload->>'id'
              AND p.reply_state IN ('partial','unavailable')
              AND public_hold_until(j.payload) IS NULL AND {}
            ORDER BY j.job_id LIMIT 1 FOR UPDATE OF j SKIP LOCKED
        )
        UPDATE jobs j SET state='ready',last_error_code='reply_check',
            attempts=least(attempts,max_attempts-1),updated_at=clock_timestamp(),
            payload=j.payload||jsonb_build_object('replyCheck',
                CASE WHEN last_error_code='missing_replies' THEN 'page' ELSE 'root' END)
        FROM due WHERE j.job_id=due.job_id""").format(_PUBLIC_POST)
    )




def finish_unavailable_replies(db, job_id=None):
    """Close only an automatic first-page lookup whose complete root is saved.

    An unavailable remote post is not a deletion instruction. Keep the source
    observation, the error in the job history and the option to request a new
    public snapshot. Never consume a real conversation checkpoint.
    """
    guard(db)
    return db.execute(
        """WITH candidates AS (
            SELECT j.job_id, root.post_id, coalesce(j.payload->>'scope',j.job_id::text)||':fxembed' AS scope,
                   p.state AS previous_state,
                   CASE WHEN j.payload->>'replyExpected' ~ '^[0-9]{1,18}$'
                        THEN (j.payload->>'replyExpected')::bigint END AS reported
              FROM jobs j JOIN posts root ON root.post_id=j.payload->>'id'
              JOIN post_versions v ON v.version_id=root.selected_version_id AND v.is_text_complete
              JOIN remote_posts r ON r.post_id=root.post_id AND r.reason='unavailable' AND r.resolved_at IS NULL
              JOIN targets t ON t.handle=j.payload->>'replyHandle' AND t.user_id=root.author_user_id
              LEFT JOIN source_progress p ON p.scope=coalesce(j.payload->>'scope',j.job_id::text)||':fxembed'
             WHERE (%s::bigint IS NULL OR j.job_id=%s) AND j.job_type='status' AND j.state='paused'
               AND j.last_error_code='reply_scope_changed' AND j.payload->>'replyQueue'='true'
               AND j.payload->>'source'='fxembed' AND j.payload->>'userId'=root.author_user_id
               AND NOT root.is_stub AND root.availability IN ('available','unknown')
               AND t.source='fxembed' AND t.state IN ('waiting','syncing','ready')
               AND (NOT j.payload ? 'checkpointOwner' OR j.payload->>'checkpointOwner'=root.author_user_id)
               AND NOT j.payload ?| ARRAY['mark','privateUid','requiresLogin','loginRequired','replyRechecks',
                                           'cursor','mirrorIssuer','replyTraversal']
               AND NOT EXISTS (SELECT FROM exclusions WHERE post_id=root.post_id)
               AND NOT public_post_locked(root.post_id,root.author_user_id)
               AND NOT EXISTS (SELECT FROM private_fx_progress WHERE job_id=j.job_id)
               AND NOT EXISTS (SELECT FROM private_fx_runs WHERE job_id=j.job_id)
               AND NOT EXISTS (SELECT FROM protected_authors WHERE user_id=t.user_id OR handle=t.handle)
               AND NOT EXISTS (SELECT FROM remote_accounts WHERE resolved_at IS NULL
                               AND (user_id=t.user_id OR handle=t.handle))
               AND NOT EXISTS (SELECT FROM jobs n WHERE n.job_type='status' AND n.payload->>'id'=root.post_id
                    AND n.job_id<>j.job_id AND (n.state IN ('ready','leased') OR n.job_id>j.job_id))
             FOR UPDATE OF j
        ), closed AS (
            INSERT INTO source_progress AS p(scope,provider,mode,target,state,reply_state,reported_replies)
            SELECT scope,'fxembed','status',post_id,'endpoint_exhausted','visible_only',reported FROM candidates
            ON CONFLICT(scope) DO UPDATE SET state='endpoint_exhausted',reply_state='visible_only',
                reported_replies=coalesce(p.reported_replies,excluded.reported_replies),updated_at=clock_timestamp()
            WHERE p.provider='fxembed' AND p.mode='status' AND p.target=excluded.target
              AND p.cursor IS NULL AND p.pages=0 AND p.endpoint IS NULL
              AND p.state IN ('http_404','http_410','post_unavailable') AND p.reply_state='unavailable'
            RETURNING scope
        )
        UPDATE jobs j SET state='succeeded',last_error_code=NULL,updated_at=clock_timestamp(),
              payload=j.payload||jsonb_strip_nulls(jsonb_build_object('replyClosedReason','remote_unavailable',
                       'replyClosedFrom',j.last_error_code,'replySourceState',c.previous_state))
          FROM candidates c JOIN closed USING(scope) WHERE j.job_id=c.job_id""",
        (job_id, job_id),
    ).rowcount


def resume_reply_scope(db, maximum):
    """A parent may recover from a temporary pause after its replies stopped.

    Re-admit only the latest eligible child. Never reopen a manual pause or
    move a conversation cursor to a different post, owner or source.
    """
    return db.execute(
        sql.SQL("""WITH due AS (
            SELECT j.job_id FROM jobs j
              JOIN posts p ON p.post_id=j.payload->>'id'
             WHERE j.job_type='status' AND j.state='paused' AND j.last_error_code='reply_scope_changed'
               AND j.payload->>'source'='fxembed' AND j.payload->>'replyQueue'='true'
               AND j.payload->>'userId'=p.author_user_id
               AND (NOT j.payload ? 'replyOwnerId' OR j.payload->>'replyOwnerId'=p.author_user_id)
               AND NOT j.payload ?| ARRAY['anchorPostId','loginRequired','requiresLogin']
               AND p.availability IN ('available','unknown') AND j.run_after<=now()
               AND public_hold_until(j.payload) IS NULL AND {}
               AND (SELECT count(*) FROM jobs WHERE payload ?| ARRAY['replyQueue','replyRechecks']
                    AND (state='ready' OR state='leased'))<%s
             ORDER BY j.updated_at,j.job_id LIMIT 1 FOR UPDATE OF j SKIP LOCKED
        )
        UPDATE jobs j SET state='ready',last_error_code=NULL,updated_at=clock_timestamp(),
               attempts=greatest(0,j.attempts-1)
          FROM due WHERE j.job_id=due.job_id RETURNING j.job_id""").format(_PUBLIC_POST),
        (maximum,),
    ).fetchone()
