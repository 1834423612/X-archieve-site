-- Administrator report, using only complete minute buckets in our own DB.
-- The last two columns model an IDEAL transport for the pool only.
-- They do not measure Cloudflare bills, retries, RPC, CPU or R2 spend.
WITH span AS (
    SELECT date_trunc('minute', now()) AS stop
), usage AS (
    SELECT s.source, s.minute, s.requests, s.failed, s.limited, s.pool_waits
      FROM xarchive.queue_source_minutes s CROSS JOIN span
     WHERE s.minute >= span.stop - interval '24 hours' AND s.minute < span.stop
       AND s.requests > 0
)
SELECT source, count(*) AS active_minutes, sum(requests) AS reads,
       sum(failed) AS failures, sum(limited) AS limited,
       sum(pool_waits) AS waits, max(requests) AS peak_per_minute,
       CASE WHEN source='pool' THEN sum(ceil(requests / 16.0)) END AS estimated_upgrades,
       CASE WHEN source='pool' THEN round(
           100 * (1 - sum(ceil(requests / 16.0)) / nullif(sum(requests),0)), 2
       ) END AS estimated_outer_request_savings_pct
  FROM usage
 GROUP BY source ORDER BY source;
