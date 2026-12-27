-- Every live byte reference, including retained revisions, profiles and
-- in-flight work. Exclusion fingerprints and block rules contain hashes only.
CREATE INDEX jobs_object_refs ON jobs(object_sha256) WHERE object_sha256 IS NOT NULL;
CREATE VIEW object_references AS
    SELECT object_sha256 AS sha256 FROM media_variants WHERE object_sha256 IS NOT NULL
    UNION ALL SELECT body_object_sha256 FROM raw_responses WHERE body_object_sha256 IS NOT NULL
    UNION ALL SELECT object_sha256 FROM jobs WHERE object_sha256 IS NOT NULL;

-- Keep repair scans off the request/download path. Multiple worker processes
-- share the same deadline and the archive write lock.
CREATE TABLE object_gc_schedule (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    next_scan timestamptz NOT NULL DEFAULT now()
);
INSERT INTO object_gc_schedule DEFAULT VALUES;
CREATE INDEX retired_generations ON object_replicas(replica_id) WHERE retired;
