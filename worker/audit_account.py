"""Read-only archive inventory. Run python -m worker.audit_account HANDLE ...

Counts cover recorded timeline entries, not the entire upstream history. Storage
figures use the last verification recorded in PostgreSQL, without contacting a
provider, making new object requests or exposing media links. Hashes shared by
accounts count once per account, so do not sum accounts for bucket billing.
Download latency spans enqueue to success, including waiting and retries.
Elapsed milliseconds measure the inventory query, not the archive duration.
"""

import argparse
import json
import time
from collections import Counter
from datetime import datetime

import psycopg

from .database import connect
from .ingest import handle

TIMELINE = """
SELECT count(*) FILTER (WHERE e.event_kind='original') AS original,
       count(*) FILTER (WHERE e.event_kind='reply') AS reply,
       count(*) FILTER (WHERE e.event_kind='repost') AS repost,
       count(*) FILTER (WHERE e.event_at IS NULL) AS "unknownDates",
       count(DISTINCT p.post_id) AS "displayedPosts",
       count(DISTINCT p.post_id) FILTER (WHERE v.is_text_complete IS NOT TRUE) AS "unconfirmedText",
       min(e.event_at) AS "oldestEvent", max(e.event_at) AS "newestEvent",
       min(e.first_observed_at) AS "firstObserved", max(e.last_observed_at) AS "lastObserved"
FROM timeline_events e JOIN posts p ON p.post_id=e.displayed_post_id
JOIN post_versions v ON v.version_id=p.selected_version_id
WHERE e.owner_user_id=%s
"""

# Select posts only once even when the same content occurs in multiple events.
# Only the required variants count towards slot completion. A rule-skipped slot
# still appears, so that users can identify gaps in their local archive.
MEDIA = """
WITH owned AS (
    SELECT DISTINCT displayed_post_id FROM timeline_events WHERE owner_user_id=%(uid)s
), slots AS (
    SELECT s.slot_id, s.media_kind,
           CASE WHEN p.selected_version_id=v.version_id THEN 'current' ELSE 'history' END AS area
    FROM owned e JOIN posts p ON p.post_id=e.displayed_post_id
    JOIN post_versions v ON v.post_id=p.post_id JOIN media_slots s ON s.post_version_id=v.version_id
    WHERE s.required_for_archive
    UNION ALL
    SELECT s.slot_id, s.media_kind, 'profile'
    FROM user_snapshots u JOIN media_slots s ON s.user_snapshot_id=u.snapshot_id
    WHERE u.user_id=%(uid)s AND s.required_for_archive
), variants AS (
    SELECT s.*, v.variant_id, v.state,v.object_sha256, v.verified_at, o.size_bytes,
           coalesce(v.required_for_slot, false) AS required,
           CASE WHEN v.state='verified' THEN ARRAY(
             SELECT DISTINCT r.backend FROM object_replicas r
             WHERE r.object_sha256=v.object_sha256 AND r.state='verified' AND NOT r.retired
           ) ELSE '{}'::text[] END AS copies
    FROM slots s LEFT JOIN media_variants v USING(slot_id)
    LEFT JOIN objects o ON o.sha256=v.object_sha256
), slot_health AS (
    SELECT slot_id,area,media_kind,
           CASE WHEN count(variant_id)=0 THEN 'no_variant'
                WHEN NOT bool_or(required) THEN 'not_selected'
                WHEN bool_or(required AND state='failed') THEN 'failed'
                WHEN bool_or(required AND state='unavailable') THEN 'unavailable'
                WHEN bool_or(required AND state='verified' AND cardinality(copies)=0) THEN 'no_live_replica'
                ELSE min(state) FILTER (WHERE required AND state<>'verified') END AS missing,
           bool_and('local'=ANY(copies)) FILTER (WHERE required) AS local_copy,
           bool_and('r2'=ANY(copies)) FILTER (WHERE required) AS r2_copy,
           bool_and(copies=ARRAY['r2']) FILTER (WHERE required) AS r2_only
    FROM variants GROUP BY slot_id,area,media_kind
), objects_used AS (
    SELECT DISTINCT ON (object_sha256) object_sha256,size_bytes,copies
    FROM variants WHERE required AND cardinality(copies)>0
), slot_counts AS (
    SELECT area,media_kind,missing,count(*) AS slots,
           count(*) FILTER (WHERE local_copy) AS local,
           count(*) FILTER (WHERE r2_copy) AS r2,
           count(*) FILTER (WHERE r2_only) AS "r2Only"
    FROM slot_health GROUP BY area,media_kind,missing
), tasks AS (
    SELECT j.state,j.last_error_code,j.created_at,j.updated_at
    FROM jobs j JOIN variants v ON v.variant_id=j.media_variant_id
    WHERE j.job_type='download'
), downloads AS (
    SELECT state,last_error_code,count(*) AS n FROM tasks GROUP BY state,last_error_code
), latency AS (
    SELECT count(*) AS samples,
           percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM updated_at-created_at)) AS "p50Seconds",
           percentile_cont(0.95) WITHIN GROUP (ORDER BY extract(epoch FROM updated_at-created_at)) AS "p95Seconds"
    FROM tasks WHERE state='succeeded' AND updated_at>=created_at
)
SELECT (SELECT jsonb_agg(s) FROM slot_counts s) AS slots,
       (SELECT to_jsonb(l) FROM latency l) AS latency,
       (SELECT jsonb_agg(d) FROM downloads d) AS downloads,
       (SELECT max(verified_at) FROM variants WHERE cardinality(copies)>0) AS "lastVerified",
       count(*) AS "uniqueObjects",coalesce(sum(size_bytes),0)::bigint AS "uniqueBytes",
       coalesce(sum(size_bytes) FILTER (WHERE 'local'=ANY(copies)),0)::bigint AS "localBytes",
       coalesce(sum(size_bytes) FILTER (WHERE 'r2'=ANY(copies)),0)::bigint AS "r2Bytes"
FROM objects_used
"""

JOBS = """
SELECT t.mode,t.job_state,t.last_error_code,t.job_id,t.provider,j.created_at,t.updated_at,
       p.pages,p.state AS progress,p.cursor IS NOT NULL AS has_cursor,
       CASE WHEN t.job_state='ready' THEN greatest(j.run_after,c.retry_at) END AS run_after
FROM collection_tasks t JOIN jobs j USING(job_id)
LEFT JOIN source_progress p ON p.scope=t.scope
LEFT JOIN provider_cooldowns c ON c.provider=t.provider
WHERE (t.mode IN ('timeline','window') AND lower(t.target)=%s
       AND (j.payload->>'userId' IS NULL OR j.payload->>'userId'=%s))
   OR (t.mode='status' AND t.target IN
        (SELECT displayed_post_id FROM timeline_events WHERE owner_user_id=%s))
ORDER BY t.updated_at DESC,t.job_id DESC
"""


def media_inventory(db, uid):
    storage = db.execute(MEDIA, {"uid": uid}).fetchone()
    downloads = Counter()
    errors = Counter()
    for row in storage.pop("downloads") or []:
        downloads[row["state"]] += row["n"]
        if row["last_error_code"]:
            errors[row["last_error_code"]] += row["n"]
    groups = {
        name: {
            "slots": 0,
            "verified": 0,
            "local": 0,
            "r2": 0,
            "r2Only": 0,
            "missing": Counter(),
            "kinds": Counter(),
        }
        for name in ("current", "history", "profile")
    }
    for row in storage.pop("slots") or []:
        group = groups[row["area"]]
        group["kinds"][row["media_kind"]] += row["slots"]
        for field in ("slots", "local", "r2", "r2Only"):
            group[field] += row[field]
        if row["missing"]:
            group["missing"][row["missing"]] += row["slots"]
        else:
            group["verified"] += row["slots"]
    return {
        "media": groups,
        "storage": storage,
        "downloads": downloads,
        "downloadErrors": errors,
        "downloadLatency": storage.pop("latency"),
    }


def audit_account(db, name):
    name = handle(name.removeprefix("@")).lower()
    target = db.execute(
        """SELECT user_id AS id,state,source,last_success AS "lastSuccess",
                  CASE WHEN capture_policy->>'scheduled' IS DISTINCT FROM 'false' THEN next_sync END AS "nextSync"
           FROM targets WHERE handle=%s""",
        (name,),
    ).fetchone()
    uid = target and target["id"]
    if not uid:
        # A recycled handle cannot establish identity. Avoid merging its owners.
        uid = db.execute(
            """SELECT CASE WHEN count(DISTINCT user_id)=1 THEN min(user_id) END AS id
               FROM handle_history WHERE normalized_handle=%s AND superseded_observed_at IS NULL""",
            (name,),
        ).fetchone()["id"]
    result = {
        "handle": name,
        "id": uid,
        "target": target,
        "timeline": None,
        "reportedPostCount": None,
        "media": None,
        "storage": None,
        "downloads": None,
        "downloadErrors": None,
        "downloadLatency": None,
        "sources": {},
        "sourceErrors": Counter(),
        "latestTimeline": None,
    }
    if uid:
        result["timeline"] = db.execute(TIMELINE, (uid,)).fetchone()
        count = db.execute(
            """SELECT source_post_count FROM user_snapshots
               WHERE user_id=%s AND source_post_count IS NOT NULL
               ORDER BY observed_at DESC,snapshot_id DESC LIMIT 1""",
            (uid,),
        ).fetchone()
        observation = db.execute(
            """SELECT payload->'reportedStatuses' AS statuses, payload->'reportedMedia' AS media
               FROM jobs WHERE job_type='timeline' AND payload->>'anchorUserId'=%s
               AND payload ? 'reportedStatuses' ORDER BY job_id DESC LIMIT 1""",
            (uid,),
        ).fetchone()
        if observation:
            result["reportedPostCount"] = observation["statuses"]
            result["reportedMediaCount"] = observation["media"]
        elif count:
            result["reportedPostCount"] = count["source_post_count"]
        result.update(media_inventory(db, uid))
    for job in db.execute(JOBS, (name, uid, uid)):
        result["sources"].setdefault(job["mode"], Counter())[job["job_state"]] += 1
        if job["last_error_code"]:
            result["sourceErrors"][job["last_error_code"]] += 1
        if job["mode"] == "timeline" and not result["latestTimeline"]:
            result["latestTimeline"] = {
                "id": str(job["job_id"]),
                "provider": job["provider"],
                "state": job["job_state"],
                "progress": job["progress"],
                "pages": job["pages"],
                "hasCursor": job["has_cursor"],
                "createdAt": job["created_at"],
                "updatedAt": job["updated_at"],
                "runAfter": job["run_after"],
            }
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("handles", nargs="+", metavar="HANDLE")
    args = parser.parse_args()
    started = time.monotonic()
    try:
        with connect() as db:
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            db.execute("SET LOCAL statement_timeout='30s'")
            snapshot = db.execute("SELECT now() AS at").fetchone()["at"]
            reports = [audit_account(db, name) for name in args.handles]
    except (ValueError, psycopg.Error) as exc:
        # The raw exception can contain connection parameters or statement text.
        parser.exit(1, "Account audit failed (" + type(exc).__name__ + ").\n")
    data = {
        "asOf": snapshot,
        "accounts": reports,
        "elapsedMs": round((time.monotonic() - started) * 1000, 1),
    }
    print(json.dumps(data, default=datetime.isoformat, indent=2))


if __name__ == "__main__":
    main()
