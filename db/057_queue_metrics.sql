-- Independent counters only. Do not scan, lock or rewrite the live task tables.
CREATE TABLE queue_source_minutes (
    minute timestamptz NOT NULL,
    source text NOT NULL CHECK (source IN ('official','mirror','pool')),
    requests bigint NOT NULL,
    failed bigint NOT NULL,
    limited bigint NOT NULL,
    saved_pages bigint NOT NULL,
    added bigint NOT NULL,
    last_at timestamptz NOT NULL,
    last_route text NOT NULL,
    last_status smallint,
    last_ok boolean NOT NULL,
    PRIMARY KEY (minute,source)
);

CREATE TABLE queue_job_sources (
    job_id bigint NOT NULL,
    source text NOT NULL CHECK (source IN ('official','mirror','pool')),
    requests bigint NOT NULL,
    failed bigint NOT NULL,
    limited bigint NOT NULL,
    saved_pages bigint NOT NULL,
    added bigint NOT NULL,
    last_at timestamptz NOT NULL,
    last_route text NOT NULL,
    last_status smallint,
    last_ok boolean NOT NULL,
    PRIMARY KEY (job_id,source)
);
