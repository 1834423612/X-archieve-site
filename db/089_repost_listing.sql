-- Older readers dropped the next ticket for a page of flat reposts.
-- Re-open only a detached posts-only walk after an unsuccessful HTTP 200.
-- Leave the job, public handoff, source checkpoints and all holds intact.
WITH repair AS (
    SELECT j.job_id, j.payload->'pool' AS saved, q.last_at
    FROM jobs j
    JOIN targets t ON t.handle=j.payload->>'handle' AND t.user_id=j.payload->>'anchorUserId'
    JOIN queue_job_sources q ON q.job_id=j.job_id AND q.source='pool'
       AND q.last_route='statuses' AND q.last_status=200 AND NOT q.last_ok AND q.saved_pages>0
    JOIN source_progress p ON p.scope=(j.payload->>'repliesScope')||':fxembed'
       AND p.endpoint='fxembed-v2-profile-replies' AND p.state='in_progress' AND p.cursor IS NOT NULL
    WHERE t.state='waiting' AND t.source='fxembed' AND t.capture_policy->'reply'='false'::jsonb
      AND t.capture_policy->'original' IS DISTINCT FROM 'false'::jsonb
      AND j.job_type='timeline' AND j.state='ready' AND j.attempts<j.max_attempts
      AND j.last_error_code ~ '^http_5[0-9][0-9]$'
      AND j.payload->'publicHandoff'->>'job'=j.job_id::text
      AND j.payload->'publicHandoff'->>'failed'='fxembed'
      AND j.payload->'publicHandoff'->>'error'=j.last_error_code
      AND j.payload @> '{"source":"fxembed","headRoute":"statuses","profileRoute":"statuses",
                        "deferredRoute":"statuses","backlog":true,"mediaSweepQueued":true,"recent":false,
                        "pool":{"route":"statuses","listing":true,"paged":true}}'
      AND j.payload->>'scope'=(j.payload->>'repliesScope')||':posts'
      AND j.payload->'pool'->>'uid'=t.user_id
      AND j.payload->'pool'->>'pages' ~ '^[1-9][0-9]{0,7}$'
      AND coalesce(j.payload->'pool'->>'priorPages','0') ~ '^[0-9]{1,8}$'
      AND NOT j.payload->'pool' ?| ARRAY['next','retryAt','holdUntil','issue']
      AND coalesce(j.payload->>'userId',t.user_id)=t.user_id
      AND coalesce(j.payload->>'checkpointOwner',t.user_id)=t.user_id
      AND NOT j.payload ?| ARRAY['repostRepair','recoveryRoute','privateUid','anchorPostId','mark','byHandle',
              'sweepsQueued','loginRequired','requiresLogin','publicReview','reviewParked','forceNext',
              'coverageReview','coverageFollowup','sourceRefused','retiredReason']
      AND NOT starts_with(j.dedupe_key,'enrich:') AND public_hold_until(j.payload) IS NULL
      AND NOT EXISTS (SELECT FROM protected_authors WHERE user_id=t.user_id OR handle=t.handle)
      AND NOT EXISTS (SELECT FROM remote_accounts WHERE resolved_at IS NULL AND (user_id=t.user_id OR handle=t.handle))
      AND NOT EXISTS (SELECT FROM source_progress WHERE scope=(j.payload->>'scope')||':fxembed')
      AND NOT EXISTS (SELECT FROM jobs n WHERE n.job_type='timeline' AND n.job_id<>j.job_id
            AND n.payload->>'source'='fxembed' AND n.payload->>'handle'=t.handle
            AND ((n.job_id>j.job_id AND NOT n.payload ? 'recoveryRoute')
                 OR (n.payload->>'profileRoute'='statuses' AND
                   (n.state IN ('ready','leased') OR n.last_error_code='manual_pause' OR n.created_at>=j.created_at))))
    FOR UPDATE OF j,t SKIP LOCKED
)
UPDATE jobs j SET updated_at=clock_timestamp(), payload=j.payload||jsonb_build_object(
    'repostRepair',true, 'pool', (r.saved - ARRAY['pages','listing','paged','seen','empty','walkData','knownPage'])
        ||jsonb_build_object('priorPages',coalesce((r.saved->>'priorPages')::integer,0)+(r.saved->>'pages')::integer,
             'retryAt',ceil(extract(epoch FROM r.last_at+interval '10 minutes'))::bigint))
FROM repair r WHERE j.job_id=r.job_id;
