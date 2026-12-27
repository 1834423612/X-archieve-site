-- Account verification is a separate request, never a timeline cursor.
ALTER TABLE private_fx_runs ADD COLUMN alternate_profile boolean NOT NULL DEFAULT false;
