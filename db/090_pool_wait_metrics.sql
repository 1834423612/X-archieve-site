-- Subset of failed HTTP requests explicitly deferred by the pool.
-- Older samples do not carry this signal. Do not infer it from 503 alone.
SET LOCAL lock_timeout = '3s';
ALTER TABLE queue_source_minutes ADD COLUMN pool_waits bigint NOT NULL DEFAULT 0;
ALTER TABLE queue_job_sources ADD COLUMN pool_waits bigint NOT NULL DEFAULT 0;
