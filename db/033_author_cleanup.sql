-- Old decisions have no metadata. Keep only lineage and digests for new ones.
ALTER TABLE exclusions ADD COLUMN fingerprints jsonb;

-- Short-lived, single-author selection proofs. No post contents are copied here.
CREATE TABLE author_cleanup_previews (
    token uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    author_id text NOT NULL REFERENCES users(user_id),
    selection_sha256 text NOT NULL CHECK (selection_sha256 ~ '^[a-f0-9]{64}$'),
    expires_at timestamptz NOT NULL DEFAULT (clock_timestamp() + interval '5 minutes')
);
CREATE INDEX cleanup_preview_expiry ON author_cleanup_previews(expires_at);
