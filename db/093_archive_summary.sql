-- The sidebar and author directory only need imports and explicit requests.
-- Keep the endpoint predicate in sync with reader.ARCHIVE_SUBJECTS.
CREATE INDEX IF NOT EXISTS raw_archive_imports_idx
    ON xarchive.raw_responses (response_id, endpoint_name)
    WHERE endpoint_name IN ('import','restore','gallery-dl','muse-xkit-fxembed');
CREATE INDEX IF NOT EXISTS jobs_archive_requests_idx
    ON xarchive.jobs ((payload->>'id'))
    WHERE job_type='status' AND parent_job_id IS NULL
      AND NOT payload ?| ARRAY['mark','replyQueue'] AND NOT starts_with(dedupe_key,'enrich:');

-- Small ordered index for counting required slots without sorting every variant.
CREATE INDEX IF NOT EXISTS required_media_slots_idx
    ON xarchive.media_variants (slot_id) WHERE required_for_slot;
