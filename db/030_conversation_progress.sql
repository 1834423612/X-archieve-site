-- Persist only record IDs for resumable deduplication. Bodies remain record scoped.
ALTER TABLE source_progress
    ADD COLUMN endpoint text,
    ADD COLUMN reported_replies bigint,
    ADD COLUMN reply_state text,
    ADD COLUMN reply_ids text[],
    ADD COLUMN direct_reply_ids text[],
    ADD COLUMN reply_count integer GENERATED ALWAYS AS (cardinality(reply_ids)) STORED,
    ADD COLUMN direct_reply_count integer GENERATED ALWAYS AS (cardinality(direct_reply_ids)) STORED;

CREATE TABLE provider_cooldowns (
    provider text PRIMARY KEY,
    retry_at timestamptz NOT NULL
);
