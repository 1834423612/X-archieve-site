-- A scoped proof cannot be passed as a UUID to author cleanup or to the legacy
-- deletion APIs. A separate, unexposed operation ID makes a confirmation retry safe.
CREATE TABLE selection_cleanup_previews (
    token text PRIMARY KEY DEFAULT ('selection.' || gen_random_uuid()::text),
    operation_id uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
    selection_sha256 text NOT NULL CHECK (selection_sha256 ~ '^[a-f0-9]{64}$'),
    expires_at timestamptz NOT NULL DEFAULT (clock_timestamp() + interval '5 minutes')
);
CREATE INDEX selection_cleanup_expiry ON selection_cleanup_previews(expires_at);
