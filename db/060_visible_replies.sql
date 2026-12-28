-- A reply total is a hint, not a promise of access. Only relabel completed
-- snapshots. Never consume a live lease, a real cursor or a failed checkpoint.
-- Backups also contain completed progress without its original job.
SELECT pg_advisory_xact_lock(735399401);

UPDATE source_progress p SET reply_state='visible_only'
WHERE p.provider='fxembed' AND p.mode='status'
  AND p.state='endpoint_exhausted' AND p.cursor IS NULL AND p.endpoint IS NOT NULL
  AND ((p.reply_state='partial' AND p.reported_replies>coalesce(p.direct_reply_count,0))
       OR (p.reply_state='status_only' AND p.reported_replies IS DISTINCT FROM 0))
  AND EXISTS (SELECT FROM posts root JOIN post_versions v ON v.version_id=root.selected_version_id
              WHERE root.post_id=p.target AND NOT root.is_stub AND v.is_text_complete)
  AND NOT EXISTS (SELECT FROM jobs j WHERE j.job_type='status' AND j.state<>'succeeded'
              AND j.payload->>'id'=p.target AND j.payload->>'source'='fxembed'
              AND coalesce(j.payload->>'scope',j.job_id::text)||':fxembed'=p.scope);
