-- Only digests of high entropy random session codes are retained.
CREATE TABLE private_fx_admin (
    token_hash text PRIMARY KEY,
    code_tag text NOT NULL,
    origin text NOT NULL,
    expires_at timestamptz NOT NULL DEFAULT clock_timestamp()+interval '24 hours'
);
ALTER TABLE private_fx_progress ADD COLUMN listing text NOT NULL DEFAULT 'replies'
    CHECK (listing IN ('replies','statuses'));
CREATE TABLE private_fx_runs (
    run_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    job_id bigint UNIQUE NOT NULL,
    owner_hash text NOT NULL,
    code_tag text NOT NULL,
    session_tag text NOT NULL,
    kind text NOT NULL,
    subject text NOT NULL,
    target_uid text,
    observed_at timestamptz NOT NULL,
    listing text NOT NULL DEFAULT 'replies' CHECK (listing IN ('replies','statuses')),
    state text NOT NULL CHECK(state IN ('queued','running','waiting','done','failed','stopped')),
    requests integer NOT NULL DEFAULT 0,
    pages integer NOT NULL DEFAULT 0,
    page_tag text,
    repeats integer NOT NULL DEFAULT 0,
    due_at timestamptz,
    message text,
    changed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE UNIQUE INDEX private_fx_one_active ON private_fx_runs ((true))
    WHERE state IN ('queued','running','waiting');
