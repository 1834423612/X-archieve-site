CREATE TABLE reading_exports (
    export_id uuid PRIMARY KEY,
    account_id text NOT NULL REFERENCES users(user_id),
    job_id bigint NOT NULL UNIQUE REFERENCES jobs(job_id),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    expires_at timestamptz,
    revoked_at timestamptz,
    cleaned_at timestamptz,
    size_bytes bigint CHECK (size_bytes >= 0),
    events integer,
    missing_attachments integer
);
CREATE INDEX reading_exports_account ON reading_exports(account_id, created_at DESC);
CREATE INDEX reading_exports_expiration ON reading_exports(expires_at) WHERE cleaned_at IS NULL;

CREATE TABLE reading_export_posts (
    export_id uuid NOT NULL REFERENCES reading_exports(export_id) ON DELETE CASCADE,
    post_id text NOT NULL,
    PRIMARY KEY (export_id, post_id)
);
CREATE INDEX reading_export_membership ON reading_export_posts(post_id);

-- Keep the last deletion even when an operator later permits a new capture.
CREATE SEQUENCE reading_export_epoch;
CREATE TABLE reading_export_deletions (
    post_id text PRIMARY KEY,
    deletion_epoch bigint NOT NULL
);

CREATE FUNCTION revoke_reading_exports() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO reading_export_deletions(post_id,deletion_epoch)
    VALUES (NEW.post_id,nextval('reading_export_epoch'))
    ON CONFLICT (post_id) DO UPDATE SET deletion_epoch=excluded.deletion_epoch;
    UPDATE reading_exports e SET revoked_at=clock_timestamp()
    FROM reading_export_posts p
    WHERE p.post_id=NEW.post_id AND e.export_id=p.export_id AND e.revoked_at IS NULL;
    RETURN NEW;
END;
$$;
CREATE TRIGGER reading_exports_exclusion AFTER INSERT ON exclusions
FOR EACH ROW EXECUTE FUNCTION revoke_reading_exports();
