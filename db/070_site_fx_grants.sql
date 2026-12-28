-- Keep already confirmed, job-scoped grants across the site login upgrade.
-- New grants identify the authorizing administrator, never a browser token.
ALTER TABLE private_fx_runs
    ADD COLUMN authorized_by bigint REFERENCES site_users(id),
    ALTER COLUMN owner_hash DROP NOT NULL,
    ALTER COLUMN code_tag DROP NOT NULL,
    ADD CONSTRAINT private_fx_authority CHECK (
        authorized_by IS NOT NULL OR (owner_hash IS NOT NULL AND code_tag IS NOT NULL)
    );
