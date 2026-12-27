-- Only local 5xx/network failures live in this table. Provider Retry-After,
-- the shared gate, per-job retries and session budgets are independent.
ALTER TABLE timeline_health
    ADD COLUMN last_error_code text,
    ADD COLUMN probing boolean NOT NULL DEFAULT false;

-- Move old 15/30/60 minute local waits onto the new five-minute ceiling.
-- Stagger already overdue probes. Never shorten a lease or a provider limit.
WITH old_waits AS (
    SELECT source,route,pagination, row_number() OVER (ORDER BY retry_at,source,route,pagination) AS slot
    FROM timeline_health
    WHERE level>1 AND retry_at>clock_timestamp() AND last_failure IS NOT NULL
      AND retry_at-last_failure>=interval '14 minutes'
)
UPDATE timeline_health h SET retry_at=least(h.retry_at,
        greatest(h.last_failure+interval '5 minutes',clock_timestamp()+make_interval(secs=>60+10*w.slot)))
FROM old_waits w
WHERE (w.source,w.route,w.pagination)=(h.source,h.route,h.pagination);
