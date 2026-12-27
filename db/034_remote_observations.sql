-- Provider visibility is independent of local access, versions and exclusions.
CREATE TABLE remote_accounts (
    handle text PRIMARY KEY,
    user_id text,
    reason text NOT NULL CHECK (reason IN ('suspended','protected','unavailable')),
    observed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    resolved_at timestamptz
);
CREATE INDEX remote_accounts_current ON remote_accounts(user_id) WHERE resolved_at IS NULL;

CREATE TABLE remote_posts (
    post_id text PRIMARY KEY REFERENCES posts(post_id) ON DELETE CASCADE,
    reason text NOT NULL CHECK (reason IN ('deleted','restricted','unavailable')),
    observed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    resolved_at timestamptz
);
CREATE INDEX remote_posts_current ON remote_posts(post_id) WHERE resolved_at IS NULL;

-- Only promote an existing, explicit protected-profile failure. No inference
-- from old pagination errors, missing rows, disabled targets or HTTP 5xx.
INSERT INTO remote_accounts(handle,user_id,reason,observed_at)
SELECT t.handle,t.user_id,'protected',j.updated_at
FROM targets t JOIN LATERAL (
    SELECT state,last_error_code,updated_at FROM jobs
    WHERE job_type='timeline' AND payload->>'source'='fxembed'
        AND lower(payload->>'handle')=t.handle
    ORDER BY updated_at DESC,job_id DESC LIMIT 1
) j ON true
WHERE j.state='paused' AND t.state='paused' AND j.last_error_code='profile_protected';
