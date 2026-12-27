-- The scheduler checks for stranded requests before each source claim.
-- Keep downloads and completed pages out of that scan.
CREATE INDEX IF NOT EXISTS jobs_stranded_source_idx ON jobs(last_error_code,job_id)
    WHERE job_type IN ('timeline','status') AND payload->>'source'='fxembed'
      AND state IN ('paused','dead_letter') AND attempts>0;
CREATE INDEX IF NOT EXISTS jobs_collection_recent_idx ON jobs(updated_at DESC,job_id DESC)
    WHERE job_type IN ('timeline','window','status');
