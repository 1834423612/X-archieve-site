"""Deletion impact and cleanup receipts. All mutation decisions use the archive write lock."""

import uuid

from werkzeug.exceptions import Conflict

from .ingest import exclude_many, guard, identifier
from .journal import remember, save_fingerprints


def selection(value):
    if not isinstance(value, list) or not 1 <= len(value) <= 500:
        raise ValueError("Select 1 to 500 post IDs")
    return sorted({identifier(pid) for pid in value})


def objects_for(db, ids):
    return db.execute(
        """WITH selected AS (
        SELECT mv.variant_id, mv.object_sha256 sha FROM media_variants mv JOIN media_slots s USING(slot_id)
        JOIN post_versions pv ON pv.version_id=s.post_version_id
        WHERE pv.post_id=ANY(%s) AND mv.object_sha256 IS NOT NULL)
        SELECT o.sha256,o.size_bytes,EXISTS (
            SELECT 1 FROM media_variants mv WHERE mv.object_sha256=o.sha256 AND NOT EXISTS
            (SELECT 1 FROM selected s WHERE s.variant_id=mv.variant_id))
          OR EXISTS (SELECT 1 FROM raw_responses WHERE body_object_sha256=o.sha256)
          OR EXISTS (SELECT 1 FROM jobs WHERE object_sha256=o.sha256) AS shared
        FROM objects o WHERE o.sha256 IN (SELECT sha FROM selected)
        AND EXISTS (SELECT 1 FROM object_replicas r WHERE r.object_sha256=o.sha256
                    AND NOT retired AND r.state<>'pending')""",
        (ids,),
    ).fetchall()


def impact(rows):
    reclaim = [r for r in rows if not r["shared"]]
    return {
        "sharedObjects": len(rows) - len(reclaim),
        "reclaimableObjects": len(reclaim),
        "reclaimableBytes": sum(r["size_bytes"] for r in reclaim),
    }


def receipt(db, operation_id):
    row = db.execute(
        """SELECT operation_id::text AS "operationId", post_ids AS excluded,
        shared_objects AS "sharedObjects", reclaimable_objects AS "reclaimableObjects",
        reclaimable_bytes AS "reclaimableBytes", cleanup_jobs FROM deletion_operations WHERE operation_id=%s""",
        (operation_id,),
    ).fetchone()
    if row:
        counts = db.execute(
            "SELECT state,count(*) n FROM jobs WHERE job_id=ANY(%s) GROUP BY state",
            (row.pop("cleanup_jobs"),),
        ).fetchall()
        row["cleanup"] = {c["state"]: c["n"] for c in counts}
    return row


def post_fingerprints(db, ids):
    # Keep immutable identity, version digests, verified object hashes and
    # source path hashes even for media not downloaded yet. Drop URL secrets.
    rows = db.execute(
        """SELECT p.post_id,p.author_user_id,p.source_created_at,
              array_agg(DISTINCT v.content_sha256 ORDER BY v.content_sha256) versions,
              array_agg(DISTINCT mv.object_sha256 ORDER BY mv.object_sha256)
                  FILTER (WHERE mv.object_sha256 IS NOT NULL) media,
              array_agg(DISTINCT encode(sha256(convert_to(
                  split_part(split_part(mv.source_url,'?',1),'#',1),'UTF8')),'hex'))
                  FILTER (WHERE mv.source_url IS NOT NULL) sources
           FROM posts p JOIN post_versions v USING(post_id)
           LEFT JOIN media_slots s ON s.post_version_id=v.version_id
           LEFT JOIN media_variants mv USING(slot_id)
           WHERE p.post_id=ANY(%s) GROUP BY p.post_id""",
        (ids,),
    )
    return {
        row["post_id"]: {
            "authorId": row["author_user_id"],
            "createdAt": row["source_created_at"].isoformat() if row["source_created_at"] else None,
            "versions": row["versions"],
            "media": row["media"] or [],
            "sources": sorted(row["sources"] or []),
        }
        for row in rows
    }


def remove_posts(db, ids, request_id=None):
    guard(db)
    ids = selection(ids)
    key = uuid.uuid4() if request_id is None else uuid.UUID(str(request_id))
    previous = receipt(db, key)
    if previous:
        if previous["excluded"] != ids:
            raise Conflict("Request ID already used for another selection")
        return previous
    rows = objects_for(db, ids)
    totals = impact(rows)
    reclaim = [r["sha256"] for r in rows if not r["shared"]]
    replicas = [
        str(r["replica_id"])
        for r in db.execute(
            """SELECT replica_id FROM object_replicas
               WHERE NOT retired AND state<>'pending' AND object_sha256=ANY(%s)""",
            (reclaim,),
        )
    ]
    existing = {
        row["post_id"]
        for row in db.execute("SELECT post_id FROM exclusions WHERE post_id=ANY(%s)", (ids,))
    }
    fresh = [pid for pid in ids if pid not in existing]
    fingerprints = post_fingerprints(db, fresh)
    for pid in fresh:
        remember(pid, fingerprints.get(pid))
    exclude_many(db, fresh)
    save_fingerprints(db, fingerprints)
    jobs = [
        r["job_id"]
        for r in db.execute(
            "SELECT job_id FROM jobs WHERE job_type='gc' AND dedupe_key=ANY(%s)", (replicas,)
        )
    ]
    db.execute(
        """INSERT INTO deletion_operations(operation_id,post_ids,shared_objects,reclaimable_objects,reclaimable_bytes,cleanup_jobs)
        VALUES (%s,%s,%s,%s,%s,%s)""",
        (
            key,
            ids,
            totals["sharedObjects"],
            totals["reclaimableObjects"],
            totals["reclaimableBytes"],
            jobs,
        ),
    )
    return receipt(db, key)
