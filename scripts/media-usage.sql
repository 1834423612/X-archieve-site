-- Administrator report. Count each verified digest once, regardless of
-- references, delivery backend, or the number of physical replicas.
WITH usage AS (
    SELECT v.object_sha256 AS sha256,
           CASE WHEN min(s.role) = max(s.role) THEN min(s.role) ELSE 'shared' END AS role
      FROM xarchive.media_variants v JOIN xarchive.media_slots s USING (slot_id)
     WHERE v.state = 'verified' AND v.object_sha256 IS NOT NULL
     GROUP BY v.object_sha256
)
SELECT role, count(*) AS unique_files, sum(o.size_bytes) AS bytes
  FROM usage JOIN xarchive.objects o USING (sha256)
 GROUP BY role ORDER BY bytes DESC, role;
