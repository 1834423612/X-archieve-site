-- Delayed retries remain cancellable, but do not own the single execution slot.
-- Keep private_fx_one_active unchanged. Closed grants are not reactivated.
ALTER TABLE private_fx_runs
    DROP CONSTRAINT private_fx_runs_state_check,
    ADD CONSTRAINT private_fx_runs_state_check
        CHECK (state IN ('queued','running','waiting','retry','quota','done','failed','stopped')),
    ADD COLUMN retries integer NOT NULL DEFAULT 0 CHECK (retries >= 0);

CREATE INDEX private_fx_retry_order ON private_fx_runs(due_at,run_id) WHERE state='retry';
