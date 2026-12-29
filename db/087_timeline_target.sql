-- Find a newer task for one account without scanning unrelated timelines.
CREATE INDEX IF NOT EXISTS jobs_timeline_target ON xarchive.jobs ((payload->>'handle'),job_id)
    WHERE job_type='timeline';

-- A cancelled concurrent prebuild can leave a ready but unusable index.
-- Never mark this migration complete just because the name already exists.
DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_index
               WHERE indexrelid='xarchive.jobs_timeline_target'::regclass
                 AND indrelid='xarchive.jobs'::regclass AND NOT indisvalid) THEN
        REINDEX INDEX xarchive.jobs_timeline_target;
    END IF;
END $$;

-- Only manual subjects participate in the latest-login eligibility check.
-- The CASE matches private_targets, including old mixed-case handles.
CREATE INDEX IF NOT EXISTS jobs_manual_subject ON xarchive.jobs (
    job_type, (CASE WHEN job_type='timeline' THEN lower(payload->>'handle')
                    ELSE payload->>'id' END), updated_at DESC, job_id DESC
) WHERE job_type IN ('timeline','status') AND payload->>'source'='fxembed'
    AND parent_job_id IS NULL AND NOT starts_with(dedupe_key,'enrich:')
    AND NOT payload ?| ARRAY['mark','recoveryRoute','replyQueue']
    AND payload->>'backlog' IS DISTINCT FROM 'true';

-- Only legacy repost wrappers can ever be repair candidates.
CREATE INDEX IF NOT EXISTS legacy_reposts_by_owner
    ON xarchive.timeline_events(owner_user_id,displayed_post_id)
    WHERE event_kind='repost' AND source_event_id=displayed_post_id;
