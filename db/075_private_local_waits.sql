-- Waiting for the local database does not spend a provider request.
ALTER TABLE private_fx_runs
    ADD COLUMN local_waits integer NOT NULL DEFAULT 0 CHECK (local_waits >= 0);
