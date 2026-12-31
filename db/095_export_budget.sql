-- A single daily aggregate per site. No user, filename, token or object key.
-- The builder reserves in a separate transaction before any storage request.
CREATE TABLE reading_export_usage (
    day date PRIMARY KEY,
    bytes bigint NOT NULL CHECK (bytes >= 0),
    calls integer NOT NULL CHECK (calls >= 0),
    writes integer NOT NULL CHECK (writes >= 0),
    reads integer NOT NULL CHECK (reads >= 0)
);
