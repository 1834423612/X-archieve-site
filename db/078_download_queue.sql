-- Match the download lane's priority expression so that SKIP LOCKED can
-- stop at the first eligible attachment, even with a large backlog.
CREATE INDEX IF NOT EXISTS jobs_download_claim_idx ON xarchive.jobs (
    (CASE
       WHEN payload->>'forceNext'='single' THEN least(priority,70)
       WHEN payload->>'forceNext'='batch' THEN least(priority,80)
       WHEN state='leased' THEN least(priority,85)
       WHEN last_error_code='source_check' THEN least(priority,90)
       ELSE priority END), run_after, job_id
) WHERE job_type='download' AND state IN ('ready','leased') AND attempts<max_attempts;
CREATE INDEX IF NOT EXISTS jobs_source_pending_idx ON xarchive.jobs (job_type, state, run_after)
    WHERE job_type<>'download' AND state IN ('ready','leased');
CREATE INDEX IF NOT EXISTS jobs_pool_recent_idx ON xarchive.jobs (updated_at)
    WHERE job_type IN ('timeline','status') AND payload->>'source'='fxembed' AND payload ? 'pool';
