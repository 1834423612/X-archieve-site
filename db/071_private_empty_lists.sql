-- Store which missing timeline families already returned a valid empty list.
-- A NULL set identifies an older run with only per-request evidence.
ALTER TABLE private_fx_runs ADD COLUMN empty_families text[];
ALTER TABLE private_fx_runs ALTER COLUMN empty_families SET DEFAULT '{}';
