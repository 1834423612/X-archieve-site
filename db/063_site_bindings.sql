-- A decision covers exactly one profile and grants no general capture right.
CREATE TABLE site_bindings (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  owner_id bigint NOT NULL REFERENCES site_users ON DELETE CASCADE,
  handle text NOT NULL,
  state text NOT NULL CHECK (state IN ('pending','approved','declined')),
  requested_at timestamptz NOT NULL DEFAULT now(),
  decided_at timestamptz,
  UNIQUE (owner_id,handle)
);
CREATE INDEX site_bindings_inbox ON site_bindings(requested_at) WHERE state='pending';
