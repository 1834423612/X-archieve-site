from flask import Blueprint, abort, request

from . import cleanup
from .database import connect
from .deletions import impact, objects_for, receipt, remove_posts
from .ingest import guard, identifier
from .journal import allow_future, remember_rule
from .media import variant_info

organize = Blueprint("organize", __name__)


@organize.get("/api/accounts/<uid>/cleanup")
def author_posts(uid):
    with connect() as db:
        return cleanup.list_posts(db, uid, request.args)


@organize.post("/api/accounts/<uid>/cleanup/preview")
def preview_cleanup(uid):
    with connect() as db:
        return cleanup.preview(db, uid, request.get_json())


@organize.post("/api/accounts/<uid>/cleanup/confirm")
def confirm_cleanup(uid):
    with connect() as db:
        return cleanup.confirm(db, uid, request.get_json())


@organize.get("/api/cleanup/authors/<uid>")
def archived_posts(uid):
    with connect() as db:
        return cleanup.list_posts(db, uid, request.args, archived=True)


@organize.post("/api/cleanup/preview")
def preview_selection():
    with connect() as db:
        return cleanup.preview_selection(db, request.get_json())


@organize.post("/api/cleanup/confirm")
def confirm_selection():
    with connect() as db:
        return cleanup.confirm_selection(db, request.get_json())


@organize.get("/api/organize")
def overview():
    with connect() as db:
        groups = db.execute("""WITH refs AS (
          SELECT DISTINCT v.object_sha256 sha,pv.post_id id,left(chosen.full_text,160) text
          FROM media_variants v JOIN media_slots s USING(slot_id) JOIN post_versions pv ON pv.version_id=s.post_version_id
          JOIN posts p ON p.post_id=pv.post_id JOIN post_versions chosen ON chosen.version_id=p.selected_version_id
          WHERE v.state='verified' AND s.media_kind='image')
          SELECT refs.sha,o.size_bytes AS bytes,count(*) AS references,
                 jsonb_agg(jsonb_build_object('id',id,'text',text) ORDER BY id) AS posts
          FROM refs JOIN objects o ON o.sha256=refs.sha GROUP BY refs.sha,o.size_bytes
          HAVING count(*)>1 ORDER BY count(*) DESC,refs.sha LIMIT 100""").fetchall()
        exclusions = db.execute(
            """SELECT post_id AS id,excluded_at AS "excludedAt" FROM exclusions ORDER BY excluded_at DESC LIMIT 200"""
        ).fetchall()
        for row in exclusions:
            row["excludedAt"] = row["excludedAt"].isoformat()
        rules = db.execute(
            "SELECT user_id author,sha256 sha FROM media_rules ORDER BY user_id,sha256"
        ).fetchall()
        recent = db.execute(
            "SELECT operation_id FROM deletion_operations ORDER BY created_at DESC LIMIT 12"
        )
        operations = [receipt(db, r["operation_id"]) for r in recent.fetchall()]
        return {"duplicates": groups, "exclusions": exclusions, "rules": rules, "operations": operations}


@organize.get("/api/posts/<pid>/deletion-preview")
def deletion_preview(pid):
    with connect() as db:
        return impact(objects_for(db, [identifier(pid)]))


@organize.get("/api/deletion-operations/<uuid:key>")
def deletion_operation(key):
    with connect() as db:
        return receipt(db, key) or abort(404)


@organize.post("/api/posts/batch-delete")
@organize.post("/api/organize/delete")
def batch_delete():
    payload = request.get_json()
    if not isinstance(payload, dict):
        raise ValueError("Expected a JSON object")
    with connect() as db:
        return remove_posts(db, payload.get("post_ids", payload.get("ids")), payload.get("request_id"))


@organize.post("/api/media/<int:vid>/block")
def block_image(vid):
    with connect() as db:
        guard(db)
        row = variant_info(db, vid)
        if (
            not row
            or row["state"] != "verified"
            or row["media_kind"] != "image"
            or not row["author_user_id"]
        ):
            abort(409)
        remember_rule(row["author_user_id"], row["object_sha256"])
        db.execute(
            "INSERT INTO media_rules VALUES (%s,%s) ON CONFLICT DO NOTHING",
            (row["author_user_id"], row["object_sha256"]),
        )
        return {"author": row["author_user_id"], "sha": row["object_sha256"]}


@organize.delete("/api/exclusions/x/<pid>")
def release_exclusion(pid):
    with connect() as db:
        return {"released": pid} if allow_future(db, pid) else abort(404)
