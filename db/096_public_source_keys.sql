-- Existing public categories remain valid. Only opaque, bounded reader keys
-- may be added. An application URL, user handle or secret is never a label.
SET LOCAL lock_timeout = '450ms';
LOCK TABLE timeline_health, queue_source_minutes, queue_job_sources IN ACCESS EXCLUSIVE MODE NOWAIT;
ALTER TABLE timeline_health
    DROP CONSTRAINT timeline_health_source_check,
    ADD CONSTRAINT timeline_health_source_check
        CHECK (source IN ('official','mirror') OR source COLLATE "C" ~ '^node_[0-9a-f]{12}$');
ALTER TABLE queue_source_minutes
    DROP CONSTRAINT queue_source_minutes_source_check,
    ADD CONSTRAINT queue_source_minutes_source_check
        CHECK (source IN ('official','mirror','pool') OR source COLLATE "C" ~ '^node_[0-9a-f]{12}$');
ALTER TABLE queue_job_sources
    DROP CONSTRAINT queue_job_sources_source_check,
    ADD CONSTRAINT queue_job_sources_source_check
        CHECK (source IN ('official','mirror','pool') OR source COLLATE "C" ~ '^node_[0-9a-f]{12}$');
