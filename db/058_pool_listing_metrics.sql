-- Older pages remain in saved_pages/added. Their dedupe breakdown is unknown.
ALTER TABLE queue_source_minutes
    ADD COLUMN measured_pages bigint NOT NULL DEFAULT 0,
    ADD COLUMN empty_pages bigint NOT NULL DEFAULT 0,
    ADD COLUMN duplicate_posts bigint NOT NULL DEFAULT 0,
    ADD COLUMN excluded_posts bigint NOT NULL DEFAULT 0;

ALTER TABLE queue_job_sources
    ADD COLUMN measured_pages bigint NOT NULL DEFAULT 0,
    ADD COLUMN empty_pages bigint NOT NULL DEFAULT 0,
    ADD COLUMN duplicate_posts bigint NOT NULL DEFAULT 0,
    ADD COLUMN excluded_posts bigint NOT NULL DEFAULT 0;
