-- Only automatically scheduled sweeps with no saved page can join.
-- Retain the full audit trail and the most conservative retry deadline.
WITH ranked AS (
    SELECT j.job_id, first_value(j.job_id) OVER same AS keeper,
           max(j.run_after) OVER same AS due
    FROM jobs j
    WHERE j.job_type='timeline' AND j.state='ready' AND j.attempts<j.max_attempts
      AND j.payload->>'source'='fxembed' AND j.payload->>'backlog'='true'
      AND j.payload->>'recoveryRoute'=j.payload->>'profileRoute'
      AND j.payload->>'recoveryRoute' IN ('statuses','media','articles')
      AND j.payload->>'anchorUserId' IS NOT NULL AND j.payload->>'handle' IS NOT NULL
      AND NOT j.payload ?| ARRAY['anchorPostId','resumedCheckpoint','window','cursor']
      AND NOT EXISTS (SELECT FROM source_progress p
                      WHERE p.scope=coalesce(j.payload->>'scope',j.job_id::text)||':fxembed')
    WINDOW same AS (
      PARTITION BY j.payload->>'handle', j.payload->>'anchorUserId',
                   j.payload->>'recoveryRoute',coalesce(j.payload->>'byHandle','false')
      ORDER BY j.attempts DESC,j.job_id ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING
    )
), grouped AS (
    SELECT *, count(*) OVER (PARTITION BY keeper) AS copies FROM ranked
)
UPDATE jobs j SET
    state=CASE WHEN j.job_id=g.keeper THEN j.state ELSE 'paused' END,
    run_after=CASE WHEN j.job_id=g.keeper THEN g.due ELSE j.run_after END,
    last_error_code=CASE WHEN j.job_id=g.keeper THEN j.last_error_code ELSE 'merged_sweep' END,
    payload=CASE WHEN j.job_id=g.keeper THEN j.payload
                 ELSE j.payload||jsonb_build_object('mergedInto',g.keeper) END,
    updated_at=clock_timestamp()
FROM grouped g WHERE j.job_id=g.job_id AND g.copies>1;
