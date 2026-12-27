-- Limit guest timeline supplements independently of primary page checkpoints.
CREATE TABLE public_supplements (
    user_id text PRIMARY KEY,
    checked_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
