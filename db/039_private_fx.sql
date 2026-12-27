-- Only admission/accounting metadata. No post bodies, media, X tokens or cursors.
CREATE TABLE private_fx_requests (
    seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    job_id bigint NOT NULL,
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    session_tag text NOT NULL,
    result text NOT NULL DEFAULT 'running' CHECK (
        result IN ('running','ok','empty','missing','session','denied','rate','failed','mismatch')
    ),
    pause_until timestamptz,
    saved integer NOT NULL DEFAULT 0,
    identified boolean NOT NULL DEFAULT false,
    has_more boolean NOT NULL DEFAULT false
);
CREATE INDEX private_fx_history ON private_fx_requests(job_id,seq DESC);
CREATE INDEX private_fx_started ON private_fx_requests(started_at DESC);
