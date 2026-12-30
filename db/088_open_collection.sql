-- Expired leases, manual pauses and dead letters still need eligibility checks.
-- Keep the whole completed history out of the scheduler's writer transaction.
CREATE INDEX IF NOT EXISTS jobs_open_collection_idx ON xarchive.jobs(job_type, job_id)
    WHERE job_type IN ('timeline', 'status') AND state <> 'succeeded';

-- An interrupted online prebuild must not turn into a silent no-op at startup.
DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_index
               WHERE indexrelid='xarchive.jobs_open_collection_idx'::regclass
                 AND indrelid='xarchive.jobs'::regclass AND NOT indisvalid) THEN
        REINDEX INDEX xarchive.jobs_open_collection_idx;
    END IF;
END $$;
