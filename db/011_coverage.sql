ALTER TABLE source_progress
    ADD COLUMN provider text,
    ADD COLUMN target text,
    ADD COLUMN mode text,
    ADD COLUMN requested_from timestamptz,
    ADD COLUMN requested_until timestamptz,
    ADD COLUMN observed_from timestamptz,
    ADD COLUMN observed_until timestamptz;

CREATE VIEW collection_tasks AS
SELECT coalesce(payload->>'scope',job_id::text)||':'||(payload->>'source') AS scope,
       payload->>'source' AS provider, coalesce(payload->>'handle',payload->>'id') AS target,
       job_type AS mode, state AS job_state, job_id, last_error_code, updated_at,
       CASE WHEN job_type='window' AND (payload->'window'->>0) ~ '^-?[0-9]{1,12}$'
            THEN to_timestamp((payload->'window'->>0)::bigint) END AS requested_from,
       CASE WHEN job_type='window' AND (payload->'window'->>1) ~ '^-?[0-9]{1,12}$'
            THEN to_timestamp((payload->'window'->>1)::bigint) END AS requested_until
FROM jobs WHERE job_type IN ('timeline','window','status');

-- Preserve identifiable historical requests when the old row only contained an opaque scope.
UPDATE source_progress p SET provider=t.provider,target=t.target,mode=t.mode,
    requested_from=t.requested_from,requested_until=t.requested_until
FROM collection_tasks t WHERE t.scope=p.scope;
