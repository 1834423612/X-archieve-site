-- An incident affects one public list on one host, not all account queues.
CREATE TABLE timeline_health (
    source text NOT NULL CHECK (source IN ('official','mirror')),
    route text NOT NULL CHECK (route IN ('replies','statuses','media')),
    pagination boolean NOT NULL,
    owners text[] NOT NULL DEFAULT '{}',
    level smallint NOT NULL DEFAULT 0 CHECK (level BETWEEN 0 AND 4),
    last_failure timestamptz,
    retry_at timestamptz,
    PRIMARY KEY(source,route,pagination)
);
