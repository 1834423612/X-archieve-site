-- Older releases promoted a single ambiguous guest response to an account
-- suspension. Keep the observation and any ID as history, not as proof.
-- Only retry the latest foreground job of a paused, still-tracked public
-- target. No cursor, source limit, manual pause or private grant is reset.
WITH candidates AS (
    SELECT j.job_id,t.handle,r.user_id AS hint
    FROM targets t
    JOIN remote_accounts r ON r.handle=t.handle
    JOIN jobs j ON j.job_id=(
        SELECT h.job_id FROM jobs h WHERE h.job_type='timeline'
          AND h.payload->>'handle'=t.handle
          AND h.payload->>'backlog' IS DISTINCT FROM 'true'
        ORDER BY h.job_id DESC LIMIT 1
    )
    WHERE t.source='fxembed' AND t.state='paused'
      AND r.reason='suspended' AND r.resolved_at IS NULL
      AND (t.user_id IS NULL OR r.user_id IS NULL OR t.user_id=r.user_id)
      AND j.state='paused' AND j.last_error_code='profile_suspended'
      AND j.payload->>'source'='fxembed' AND j.attempts<j.max_attempts
      AND coalesce(j.payload->>'anchorUserId',j.payload->>'userId',t.user_id)
          IS NOT DISTINCT FROM t.user_id
      AND NOT EXISTS (SELECT FROM exclusions WHERE post_id=j.payload->>'anchorPostId')
      AND NOT EXISTS (SELECT FROM private_fx_runs g WHERE g.job_id=j.job_id)
), recheck AS (
    UPDATE jobs j SET state='ready',updated_at=clock_timestamp(),
        last_error_code='profile_unconfirmed',
        run_after=greatest(j.run_after,now()+make_interval(secs=>mod(j.job_id,30))),
        payload=(j.payload-'mirror') ||
            CASE WHEN c.hint ~ '^[1-9][0-9]{0,31}$' THEN jsonb_build_object('profileHint',c.hint)
                 ELSE '{}'::jsonb END
    FROM candidates c WHERE j.job_id=c.job_id
    RETURNING c.handle
)
UPDATE targets SET state='syncing' WHERE handle IN (SELECT handle FROM recheck);

UPDATE remote_accounts SET resolved_at=clock_timestamp()
 WHERE reason='suspended' AND resolved_at IS NULL;
UPDATE jobs SET last_error_code='profile_unconfirmed'
 WHERE job_type='timeline' AND payload->>'source'='fxembed'
   AND last_error_code='profile_suspended' AND state IN ('paused','dead_letter','ready');
