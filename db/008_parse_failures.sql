CREATE TABLE parse_failures (
    scope text NOT NULL, provider text NOT NULL,
    record_hash text NOT NULL, post_id text, body jsonb, error_code text NOT NULL,
    captured_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY(scope,record_hash),
    CHECK(post_id IS NOT NULL OR body IS NULL)
);
CREATE INDEX parse_failure_post ON parse_failures(post_id);
