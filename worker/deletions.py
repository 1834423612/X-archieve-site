"""Deletion impact and cleanup receipts. All mutation decisions use the archive write lock."""

import uuid

from werkzeug.exceptions import Conflict

from .ingest import exclude, guard, identifier
from .journal import remember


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
            (SELECT 1 FROM selected s WHERE s.variant_id=mv.variant_id)) AS shared
        FROM objects o WHERE o.sha256 IN (SELECT sha FROM selected)
        AND EXISTS (SELECT 1 FROM object_replicas r WHERE r.object_sha256=o.sha256 AND NOT retired)""",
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
            "SELECT replica_id FROM object_replicas WHERE NOT retired AND object_sha256=ANY(%s)",
            (reclaim,),
        )
    ]
    for pid in ids:
        remember(pid)
        exclude(db, pid)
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
