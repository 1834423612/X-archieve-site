-- A narrow read model, not another queue. Keep jobs as the only source of
-- truth for archives, cursor recovery, relations and manual retries. Never
-- copy response bodies, JSON, URLs, authentication or failure messages here.
CREATE TABLE xarchive.collection_history (
    job_id bigint PRIMARY KEY REFERENCES xarchive.jobs(job_id) ON DELETE CASCADE,
    updated_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL,
    mode text NOT NULL,
    provider text,
    target text,
    scope text,
    uid text,
    head boolean NOT NULL,
    independent boolean NOT NULL,
    reviewed boolean NOT NULL,
    followup boolean NOT NULL,
    listed boolean NOT NULL
);

CREATE FUNCTION xarchive.collection_receipt(j xarchive.jobs)
RETURNS xarchive.collection_history LANGUAGE sql STABLE PARALLEL SAFE AS $$
    SELECT j.job_id,j.updated_at,j.created_at,j.job_type,p->>'source',coalesce(p->>'handle',p->>'id'),
           coalesce(p->>'scope',j.job_id::text)||':'||(p->>'source'),
           CASE WHEN j.job_type='timeline' THEN p->>'anchorUserId' END,
           p ? 'headRoute' AND p->>'backlog' IS DISTINCT FROM 'true',
           coalesce(p->>'backlog'='true',false) OR j.job_type='window',
           p ? 'coverageReview',p ? 'coverageFollowup',
           NOT p ? 'retiredReason' AND j.last_error_code IS DISTINCT FROM 'merged_sweep'
    FROM (SELECT j.payload #> ARRAY[]::text[] AS p OFFSET 0) doc
$$;

CREATE FUNCTION xarchive.sync_collection_history() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP='UPDATE' AND OLD.state='succeeded' THEN
        DELETE FROM xarchive.collection_history WHERE job_id=OLD.job_id;
    END IF;
    IF NEW.state='succeeded' AND NEW.job_type IN ('timeline','status','window') THEN
        INSERT INTO xarchive.collection_history SELECT * FROM xarchive.collection_receipt(NEW);
    END IF;
    RETURN NULL;
END $$;

-- No trigger invocation during normal leasing, pagination, or media work.
CREATE TRIGGER completed_collection_insert AFTER INSERT ON xarchive.jobs FOR EACH ROW
    WHEN (NEW.state='succeeded' AND NEW.job_type IN ('timeline','status','window'))
    EXECUTE FUNCTION xarchive.sync_collection_history();
CREATE TRIGGER completed_collection_update
    AFTER UPDATE OF state,payload,job_type,created_at,updated_at,last_error_code ON xarchive.jobs
    FOR EACH ROW
    WHEN ((OLD.state='succeeded' AND OLD.job_type IN ('timeline','status','window'))
       OR (NEW.state='succeeded' AND NEW.job_type IN ('timeline','status','window')))
    EXECUTE FUNCTION xarchive.sync_collection_history();

INSERT INTO xarchive.collection_history
    SELECT r.* FROM xarchive.jobs j CROSS JOIN LATERAL xarchive.collection_receipt(j) r
    WHERE j.job_type IN ('timeline','status','window') AND j.state='succeeded';

CREATE INDEX collection_history_page_idx ON xarchive.collection_history(updated_at DESC,job_id DESC)
    WHERE listed;
ANALYZE xarchive.collection_history;

-- Include legacy window jobs in the small open set. The existing claim
-- index deliberately excludes them and remains available to the scheduler.
CREATE INDEX IF NOT EXISTS jobs_dashboard_open_idx ON xarchive.jobs(job_id)
    WHERE job_type IN ('timeline','status','window') AND state<>'succeeded';
CREATE INDEX IF NOT EXISTS progress_gaps_idx ON xarchive.source_progress(scope)
    WHERE state IN ('media_only','posts_only','partial_scan') OR reply_state='partial'
       OR (reply_state='status_only' AND reported_replies IS DISTINCT FROM 0);
