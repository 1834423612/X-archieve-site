-- Count incomplete passes separately from per-request retries. This adds no
-- grant, changes no deadline and does not resume an old completed run.
ALTER TABLE private_fx_runs
    ADD COLUMN recovery_round integer NOT NULL DEFAULT 0 CHECK (recovery_round >= 0),
    ADD COLUMN empty_rounds integer NOT NULL DEFAULT 0 CHECK (empty_rounds >= 0),
    ADD COLUMN round_empty boolean NOT NULL DEFAULT true;

-- A cursor alone cannot prove a reply-bearing list returned any posts.
ALTER TABLE private_fx_progress ADD COLUMN has_posts boolean NOT NULL DEFAULT false;
