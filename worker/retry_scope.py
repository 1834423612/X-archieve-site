"""Reopen only failed, uncommitted public probes. Never replay a saved cursor."""

from psycopg import sql

from . import handoff, source_admission

_JOB_ID = sql.SQL("j.job_id")


def retry_payload(expr, *, job_id=_JOB_ID, automatic=False):
    """Return a JSONB expression for a public job already checked by its caller.

    A stage bit alone can mean either success or failure. Require matching
    transport failure telemetry before clearing it. Only bare probes qualify,
    so unknown fields, pagination, waits and successful saves always survive.
    """
    retry = sql.SQL("""(CASE
        WHEN {p}->>'source'='fxembed' AND jsonb_typeof({p}->'pool')='object'
          AND NOT {p} ?| ARRAY['privateUid','loginRequired','requiresLogin','sourceRefused',
                               'publicReview','legacyForbiddenReview','mark','anchorPostId']
          AND NOT coalesce({p}->'publicHandoff'->'failed'='null'::jsonb,false)
        THEN coalesce((
            SELECT CASE
                -- A deliberate retry can replace an interrupted *review*
                -- without discarding the saved page count or issuer cursor.
                WHEN q.saved_pages>0 AND q.last_route={p}->>'profileRoute'
                     AND q.last_route IN ('statuses','replies')
                     AND probe=jsonb_build_object('uid',{p}->>'anchorUserId','route',q.last_route,
                           'priorPages',q.saved_pages,'added',0,'paged',true,'listing',true,'outcome','interrupted')
                     THEN jsonb_set({p},'{{pool}}',probe-'listing'-'paged'-'outcome')
                WHEN q.saved_pages>0 THEN {p}
                WHEN q.last_route='profile' AND probe='{{"profile":true}}'::jsonb
                    THEN {p}-'pool'
                WHEN q.last_route IN ('conversation','status') AND probe IN (
                     '{{"status":true}}'::jsonb, '{{"status":true,"paged":true}}'::jsonb)
                    THEN {p}-'pool'
                WHEN q.last_route=coalesce({p}->>'profileRoute', (
                    SELECT {listing} FROM targets policy WHERE policy.handle={p}->>'handle'
                      AND policy.source='fxembed'), 'replies')
                    AND q.last_route IN ('replies','statuses','media','articles')
                    AND probe-'profile' IN (
                      '{{"listing":true}}'::jsonb, '{{"listing":true,"paged":true}}'::jsonb,
                      '{{"listing":true,"paged":true,"outcome":"interrupted"}}'::jsonb)
                    THEN CASE WHEN probe ? 'profile'
                         THEN jsonb_set({p},'{{pool}}',probe-'listing'-'paged'-'outcome')
                         ELSE {p}-'pool' END
            END
            FROM queue_job_sources q
            CROSS JOIN LATERAL (SELECT {p}->'pool' AS probe) previous
            WHERE q.job_id={job_id} AND q.source='pool' AND NOT q.last_ok AND q.failed>0
              AND q.added=0 AND (q.saved_pages=0 OR (
                  {manual} AND q.limited=0 AND {p} @> '{{"recheckedPool":true,"checkpointExhausted":true}}'::jsonb
              ))
              AND (q.last_status IS NULL OR q.last_status IN (408,425) OR q.last_status BETWEEN 500 AND 599)
        ), {p})
        ELSE {p} END)""").format(p=expr, job_id=job_id, manual=sql.Literal(not automatic),
                                  listing=source_admission.initial_listing_sql("policy"))
    if automatic:
        return retry
    return sql.SQL("({}-'unreadExhausted'-'poolReprobe'-'checkpointExhausted')").format(retry)


# A failed incremental cursor may survive several successful timers. Two
# consecutive archived pages on the peer ("known") are not an end. Only
# park it after a newer completed scan covers its high watermark, shares
# two different events and the issuer has failed again without advancing.
# Bound the correlated lookup by jobs_timeline_target and the six head IDs.
_SUPERSEDED_INCREMENT = sql.SQL("""
    jobs.state='ready' AND jobs.attempts>=6 AND s.failed>=6 AND s.limited=0
    AND p.state='partial_scan' AND p.pages>=2 AND p.updated_at<=now()-interval '15 minutes'
    AND s.last_at>p.updated_at AND q.last_at<=p.updated_at
    AND q.empty_pages=0 AND q.excluded_posts=0 AND q.last_ok AND q.last_status=200
    AND q.failed=0 AND q.requests=q.saved_pages AND q.saved_pages>=2 AND q.duplicate_posts>=2
    AND jobs.payload->'pool'->'pages'=to_jsonb(q.saved_pages)
    AND jobs.payload->'pool'->'added'=to_jsonb(q.added)
    AND jobs.payload @> '{{"recent":true,"sweepsQueued":true,"listedStatuses":true,
                          "matchedAnchors":false,"pool":{{"outcome":"known"}}}}'::jsonb
    AND jobs.payload->>'headRoute'=q.last_route AND q.last_route IN ('statuses','replies')
    AND NOT jobs.payload ?| ARRAY['recoveryRoute','recheckedPool','coverageReview','window']
    AND EXISTS (
        SELECT FROM targets t
        JOIN LATERAL (
            SELECT n.job_id,n.created_at,n.payload,n.state,n.dedupe_key,n.parent_job_id FROM jobs n
            WHERE n.job_type='timeline' AND n.payload->>'handle'=jobs.payload->>'handle'
              AND n.job_id>jobs.job_id AND n.created_at>jobs.created_at
            ORDER BY n.job_id DESC LIMIT 32
        ) newer ON true
        JOIN source_progress fresh ON fresh.scope=newer.dedupe_key||':fxembed'
        WHERE t.handle=jobs.payload->>'handle' AND t.user_id=jobs.payload->>'anchorUserId'
          AND t.user_id=jobs.payload->>'userId' AND t.state='waiting' AND t.source='fxembed'
          AND t.capture_policy->>'scheduled' IS DISTINCT FROM 'false' AND t.next_sync IS NOT NULL
          AND t.last_success>=fresh.updated_at AND fresh.updated_at>p.updated_at
          AND newer.state='succeeded' AND newer.parent_job_id IS NULL
          AND newer.dedupe_key=newer.payload->>'scope' AND NOT starts_with(newer.dedupe_key,'enrich:')
          AND newer.payload @> '{{"recent":true,"source":"fxembed","listedStatuses":true}}'::jsonb
          AND newer.payload->>'headRoute'=q.last_route AND newer.payload->>'profileRoute'=q.last_route
          AND newer.payload->>'anchorUserId'=t.user_id AND newer.payload->>'userId'=t.user_id
          AND NOT newer.payload ?| ARRAY['privateUid','recoveryRoute','publicReview','mark','resumedCheckpoint',
                    'byHandle','coverageFollowup','anchorPostId','window','skippedAnchor']
          AND fresh.mode='timeline' AND fresh.provider='fxembed' AND fresh.target=t.handle
          AND fresh.endpoint=p.endpoint AND fresh.pages>=2
          AND p.observed_until BETWEEN fresh.observed_from AND fresh.observed_until
          -- A later walk can finish after the old marker even if it
          -- started earlier than that marker. A reduced or joined scan
          -- is never sufficient in that case. Require the same issuer,
          -- a clean final read, and coverage through *both* endpoints.
          AND ((fresh.state='recent_scan' AND newer.created_at>p.updated_at
                AND NOT newer.payload ? 'backlog') OR (
              fresh.state='endpoint_exhausted' AND fresh.cursor IS NULL
              AND fresh.pages>=p.pages AND fresh.observed_from<=p.observed_from
              AND p.observed_from<=p.observed_until
              AND (newer.payload->'readerIssuer') IS NOT DISTINCT FROM (jobs.payload->'readerIssuer')
              AND NOT newer.payload ?| ARRAY['mirrorIssuer','forceNext','requiresLogin','loginRequired',
                   'reviewParked','coverageReview','coverageCheck','sourceRefused','articleHead']
              AND (NOT newer.payload ? 'deferredRoute' OR newer.payload->>'deferredRoute'=q.last_route)
              AND newer.payload->'pageHistory'->>-1 IS NOT NULL
              AND q.last_route=({listing})
              AND EXISTS (
                  SELECT FROM queue_job_sources proof
                  WHERE proof.job_id=newer.job_id AND proof.source=s.source
                    AND proof.last_ok AND proof.last_status=200 AND proof.limited=0
                    AND proof.last_route=q.last_route AND proof.last_at>p.updated_at
              )
          ))
          AND jsonb_typeof(newer.payload->'listingHeads'->q.last_route)='array'
          AND (SELECT count(DISTINCT event) FROM (
                  SELECT jobs.payload->'listingHeads'->q.last_route->>idx AS event
                  FROM generate_series(0,5) AS idx
               ) old WHERE newer.payload->'listingHeads'->q.last_route ? old.event)>=2
    )
""").format(listing=source_admission.initial_listing_sql("t"))


def stop_replayed_history(db):
    """Bound a detached, failing cursor after an exhausted independent check.

    Only the page reader can prove coverage. A long duplicate walk with two
    empty pages is reason to stop spending, never proof of completion. Keep
    the issuer's last page, the user's timer and manual retry intact.
    """
    return db.execute(sql.SQL("""
        WITH stale AS (
            SELECT jobs.job_id FROM jobs
            JOIN source_progress p ON p.scope=(jobs.payload->>'scope')||':fxembed'
            JOIN queue_job_sources q ON q.job_id=jobs.job_id AND q.source='pool'
            JOIN queue_job_sources s ON s.job_id=jobs.job_id AND s.source={series}
            WHERE (jobs.state='ready' OR (jobs.state IN ('paused','dead_letter')
                     AND jobs.attempts=5 AND jobs.max_attempts=5))
              AND jobs.job_type='timeline' AND jobs.attempts>=4
              AND jobs.parent_job_id IS NULL AND jobs.payload->>'source'='fxembed'
              AND jobs.payload->>'scope'=jobs.dedupe_key AND NOT starts_with(jobs.dedupe_key,'enrich:')
              AND jobs.payload->'backlog'='true'::jsonb AND jobs.payload->'pageHistory'->>-1 IS NOT NULL
              AND jobs.last_error_code ~ '^http_5[0-9][0-9]$'
              AND {fenced_failure}
              AND public_hold_until(jobs.payload) IS NULL
              AND NOT jobs.payload ?| ARRAY['privateUid','mark','requiresLogin','loginRequired','byHandle',
                    'sourceRefused','publicReview','anchorPostId','coverageFollowup','mirrorIssuer',
                    'reviewParked','cursor','forceNext','resumedCheckpoint','checkpointExhausted']
              AND p.state IN ('page_budget','partial_scan') AND p.cursor IS NOT NULL
              AND p.provider='fxembed' AND p.target=jobs.payload->>'handle' AND p.mode='timeline'
              AND p.endpoint='fxembed-v2-profile-'||q.last_route
              AND q.last_route IN ('replies','statuses','media') AND q.last_route=jobs.payload->>'profileRoute'
              AND jobs.payload->'pool' @> jsonb_build_object('uid',jobs.payload->>'anchorUserId',
                    'route',q.last_route,'listing',true,'paged',true)
              AND NOT (jobs.payload->'pool' ?| ARRAY['next','issue','failures','standby','holdUntil','retryAt'])
              AND q.limited=0 AND q.duplicate_posts>0 AND q.measured_pages=q.saved_pages
              AND s.last_route=q.last_route AND NOT s.last_ok AND s.failed>=4
              AND 'http_'||s.last_status=jobs.last_error_code
              AND ((jobs.state='ready' AND q.added=0
                AND jobs.payload->'pool'->'added'=to_jsonb(0) AND ((
                   p.pages>=2 AND jobs.payload->'pool'->>'outcome'='replayed'
                   AND jsonb_typeof(jobs.payload->'pool'->'pages')='number'
                   AND jobs.payload->'pool'->'pages' BETWEEN to_jsonb(greatest(4,p.pages)) AND to_jsonb(q.saved_pages)
                   AND q.last_ok AND q.last_status=200 AND q.failed=0 AND q.requests=q.saved_pages AND q.empty_pages>=2
                   AND q.last_at<=now()-interval '10 minutes' AND s.last_at>=q.last_at
                   AND (q.last_at>=p.updated_at OR (
                     -- Detaching a live timer after five failed reads timestamps
                     -- its partial marker *after* the independent walk. Require
                     -- another failed read beyond that marker and a full quiet
                     -- interval. Never close a foreground or one-shot archive.
                     p.state='partial_scan' AND p.updated_at<=now()-interval '15 minutes'
                     AND s.last_at>p.updated_at AND jobs.attempts>=6 AND s.failed>=6 AND s.limited=0
                     AND q.excluded_posts=0 AND jobs.payload->'pool'->'pages'=to_jsonb(q.saved_pages)
                     AND jobs.payload @> '{{"sweepsQueued":true,"recent":true}}'::jsonb
                     AND jobs.payload->>'headRoute'=q.last_route
                     AND NOT jobs.payload ?| ARRAY['recoveryRoute','recheckedPool','coverageReview','window']
                     AND EXISTS (SELECT FROM targets t WHERE t.handle=jobs.payload->>'handle'
                         AND t.user_id=jobs.payload->>'anchorUserId' AND t.state='waiting'
                         AND t.last_success IS NOT NULL AND t.next_sync IS NOT NULL
                         AND t.capture_policy->>'scheduled' IS DISTINCT FROM 'false')
                   ))
              ) OR (
                   -- An interrupted second opinion on two entirely archived
                   -- pages must not buy seven more attempts on the same cursor.
                   p.state='partial_scan' AND p.pages=1 AND jobs.attempts>=5 AND s.failed>=5
                   AND jobs.payload @> '{{"recheckedPool":true,"recent":true,"matchedAnchors":true,"anchors":[],
                        "pool":{{"outcome":"interrupted","priorPages":2}}}}'::jsonb
                   AND jobs.payload->>'headRoute'=q.last_route AND q.last_route IN ('statuses','replies')
                   AND NOT jobs.payload ?| ARRAY['recoveryRoute','coverageReview','window']
                   AND NOT jobs.payload->'pool' ? 'pages'
                   AND q.requests=3 AND q.saved_pages=2 AND q.failed=1 AND q.empty_pages=0 AND q.excluded_posts=0
                   AND NOT q.last_ok AND (q.last_status IS NULL OR q.last_status BETWEEN 500 AND 599)
                   AND q.last_at<=now()-interval '45 seconds'
                   AND EXISTS (SELECT FROM targets t WHERE t.handle=jobs.payload->>'handle'
                       AND t.user_id=jobs.payload->>'anchorUserId' AND t.state='waiting' AND t.last_success IS NOT NULL
                       AND t.capture_policy->>'scheduled' IS DISTINCT FROM 'false' AND t.next_sync IS NOT NULL
                       AND cardinality(t.head_ids)>0 AND to_jsonb(t.head_ids)=jobs.payload->'listingHeads'->q.last_route)
              ))) OR (
                   -- Do not extend a spent retry budget from five to twelve
                   -- after a long walk actually saved posts but hit a loop.
                   -- Keep all posts, the issuer cursor and the user's timer.
                   jobs.attempts=5 AND s.failed>=5 AND p.state='partial_scan' AND p.pages>=2
                   AND jobs.payload->'sweepsQueued'='true'::jsonb
                   AND jobs.payload->>'headRoute'=q.last_route
                   AND NOT jobs.payload ?| ARRAY['recoveryRoute','recheckedPool']
                   AND jobs.payload->'pool'->>'outcome'='replayed'
                   AND jobs.payload->'pool'->'pages'=to_jsonb(q.saved_pages)
                   AND jobs.payload->'pool'->'added'=to_jsonb(q.added) AND q.added>0
                   AND q.saved_pages>=greatest(p.pages,4) AND q.empty_pages>=2
                   AND q.requests=q.saved_pages+q.failed AND q.failed BETWEEN 0 AND 1
                   AND q.excluded_posts=0 AND q.last_ok AND q.last_status=200
                   AND q.last_at<=now()-interval '1 minute' AND s.last_at>=q.last_at
                   AND EXISTS (SELECT FROM targets t WHERE t.handle=jobs.payload->>'handle'
                       AND t.user_id=jobs.payload->>'anchorUserId' AND t.state='waiting'
                       AND t.last_success IS NOT NULL AND t.next_sync IS NOT NULL)
              ) OR ({superseded}))
              AND {subject}
            ORDER BY jobs.updated_at,jobs.job_id LIMIT 8 FOR UPDATE OF jobs SKIP LOCKED
        )
        UPDATE jobs j SET state='paused',updated_at=clock_timestamp(),
               payload=j.payload||jsonb_build_object('checkpointExhausted',true)
        FROM stale WHERE j.job_id=stale.job_id
    """).format(superseded=_SUPERSEDED_INCREMENT, subject=handoff.PUBLIC_SUBJECT,
                 series=source_admission.issuer_key(series=True),
                fenced_failure=source_admission.failed_here("jobs")))


def recover_unread(db, sync_seconds):
    """Give one second look to a failed peer, then stop an unproductive head.

    The peer's attempt is free in the ordinary scheduler. Charge the second
    look here exactly once per job, not once per lease or scheduler tick.
    A transient failure is not evidence of a deletion or a successful sync.
    """
    db.execute(sql.SQL("""
        WITH candidate AS MATERIALIZED (
            SELECT jobs.job_id, q.failed, q.last_route,
                   jobs.payload ? 'poolReprobe' AS exhausted, {retry} AS revised
            FROM jobs JOIN queue_job_sources q ON q.job_id=jobs.job_id AND q.source='pool'
            WHERE jobs.state='ready' AND jobs.job_type IN ('timeline','status')
              AND jobs.payload->>'source'='fxembed' AND jobs.attempts>=2 AND jobs.attempts<jobs.max_attempts
              -- The ready index is small. A membership test for the pool key
              -- here would also read the entire historical pool index.
              AND jobs.payload->'pool' IS NOT NULL AND NOT starts_with(jobs.dedupe_key,'enrich:')
              AND (jobs.last_error_code ~ '^http_5[0-9][0-9]$' OR jobs.last_error_code IN (
                  'http_408','ReadTimeoutError','TimeoutError','ConnectTimeoutError','ConnectionResetError',
                  'ConnectionError','NewConnectionError','NameResolutionError','ProtocolError','URLError'))
              AND {fenced_failure}
              AND NOT jobs.payload ?| ARRAY['privateUid','mark','loginRequired','requiresLogin','byHandle',
                    'sourceRefused','publicReview','anchorPostId','coverageFollowup','mirrorIssuer',
                    'reviewParked','cursor','replyTraversal','forceNext','recheckedPool','supplementPage']
              AND public_hold_until(jobs.payload) IS NULL
              AND NOT EXISTS (SELECT FROM source_progress s
                   WHERE s.scope=coalesce(jobs.payload->>'scope',jobs.job_id::text)||':fxembed'
                   AND (s.pages>0 OR s.cursor IS NOT NULL OR s.endpoint IS NOT NULL))
              AND NOT q.last_ok AND q.failed>0 AND q.limited=0 AND q.added=0 AND q.saved_pages=0
              AND CASE WHEN jobs.payload ? 'poolReprobe' THEN jobs.attempts>=3
                    AND jobs.payload->'poolReprobe'->>'route'=q.last_route
                    AND jobs.payload->'poolReprobe'->'failed'<to_jsonb(q.failed)
                  ELSE q.last_at<=now()-interval '10 minutes' END
              AND NOT EXISTS (SELECT FROM jobs newer WHERE jobs.job_type='timeline'
                    AND jobs.payload->>'backlog' IS DISTINCT FROM 'true'
                    AND newer.job_type='timeline' AND newer.job_id>jobs.job_id
                    AND newer.payload->>'handle'=jobs.payload->>'handle'
                    AND newer.payload->>'backlog' IS DISTINCT FROM 'true')
              AND {subject}
              AND jobs.payload IS DISTINCT FROM ({retry})
            ORDER BY jobs.updated_at,jobs.job_id LIMIT 8 FOR UPDATE OF jobs SKIP LOCKED
        ), repaired AS (
            UPDATE jobs j SET updated_at=clock_timestamp(),
                state=CASE WHEN c.exhausted THEN 'paused' ELSE 'ready' END,
                payload=CASE WHEN c.exhausted THEN j.payload || jsonb_build_object('unreadExhausted',true)
                     ELSE c.revised || jsonb_build_object('poolReprobe',
                          jsonb_build_object('route',c.last_route,'failed',c.failed)) END
            FROM candidate c WHERE j.job_id=c.job_id
            RETURNING j.*,c.exhausted
        ), timers AS (
            UPDATE targets t SET
               state=CASE WHEN t.last_success IS NOT NULL AND t.capture_policy->>'scheduled' IS DISTINCT FROM 'false'
                        THEN 'waiting' ELSE 'paused' END,
               next_sync=greatest(t.next_sync,now()+make_interval(secs=>%s))
            FROM repaired r WHERE r.exhausted AND r.job_type='timeline' AND t.handle=r.payload->>'handle'
              AND t.state='syncing' AND r.payload->>'backlog' IS DISTINCT FROM 'true'
              AND NOT EXISTS (SELECT FROM jobs n WHERE n.job_type='timeline' AND n.job_id<>r.job_id
                    AND n.payload->>'handle'=t.handle AND n.state IN ('ready','leased')
                    AND n.payload->>'backlog' IS DISTINCT FROM 'true')
        )
        SELECT count(*) AS changed FROM repaired
    """).format(retry=retry_payload(sql.SQL("jobs.payload"), job_id=sql.SQL("jobs.job_id"), automatic=True),
                fenced_failure=source_admission.failed_here("jobs", unpinned=sql.SQL("true")),
                subject=handoff.PUBLIC_SUBJECT), (max(10800, sync_seconds),))
