-- Administrator report, using only complete minute buckets in our own DB.
-- Compare a single shared connection with eight independently rotated lanes.
-- Assume round-robin dispatch, no idle reuse across minutes, 16 reads per upgrade.
-- They do not measure Cloudflare bills, retries, RPC, CPU or R2 spend.
WITH span AS (
    SELECT date_trunc('minute', now()) AS stop
), usage AS (
    SELECT s.source, s.minute, s.requests, s.failed, s.limited, s.pool_waits,
           -- Each full round of 8 * 16 consumes eight upgrades. The
           -- remainder opens only as many lanes as receive new reads.
           (s.requests / 128) * 8 + least(mod(s.requests, 128), 8) AS upgrades_8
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
       ) END AS estimated_outer_request_savings_pct,
       CASE WHEN source='pool' THEN sum(upgrades_8) END AS estimated_upgrades_8_lanes,
       CASE WHEN source='pool' THEN round(
           100 * (1 - sum(upgrades_8) / nullif(sum(requests),0)), 2
       ) END AS estimated_savings_8_lanes_pct
  FROM usage
 GROUP BY source ORDER BY source;
