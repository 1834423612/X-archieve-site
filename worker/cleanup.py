"""Author-scoped cleanup with short-lived previews and a durable deletion receipt."""

from uuid import UUID

from .deletions import impact, objects_for, receipt, remove_posts, selection
from .ingest import digest, guard, identifier, string
from .reader import POST_FROM, POST_SELECT, iso

# Scope both the list and the write to the author's own non-repost events.
AUTHORED = """ WHERE p.author_user_id=%s AND e.owner_user_id=p.author_user_id
    AND e.event_kind<>'repost' AND e.dedupe_key='post:'||p.post_id AND NOT p.is_stub"""
FILTERS = {
    "all": "",
    "original": " AND e.event_kind='original'",
    "reply": " AND e.event_kind='reply'",
    "quote": """ AND EXISTS (SELECT 1 FROM post_relations rel
            WHERE rel.source_post_id=p.post_id AND rel.relation_type='quote_of')""",
    "media": " AND EXISTS (SELECT 1 FROM media_slots s WHERE s.post_version_id=v.version_id)",
    "article": " AND coalesce(v.rich_text->>'article','')<>''",
}
PAGE_SIZE = 40
CONFLICT = {"error": "帖子、媒体或预览状态已变化，请重新核对后再删除。"}, 409


def list_posts(db, uid, args):
    kind = args.get("kind") or "all"
    if kind not in FILTERS:
        raise ValueError("Unknown cleanup filter")
    where = AUTHORED + FILTERS[kind]
    params = [identifier(uid)]
    if query := string(args.get("q", ""), 200).strip():
        where += """ AND strpos(lower(concat_ws(' ',p.post_id,v.full_text,
                    v.rich_text->>'article')),lower(%s))>0"""
        params.append(query)
    total = db.execute("SELECT count(*) n" + POST_FROM + where, params).fetchone()["n"]
    if cursor := args.get("cursor"):
        value = int(identifier(cursor))
        if not 0 < value <= 2**63 - 1:
            raise ValueError("Invalid cleanup cursor")
        where += " AND e.event_id<%s"
        params.append(value)
    rows = db.execute(
        POST_SELECT + where + " ORDER BY e.event_id DESC LIMIT %s",
        [*params, PAGE_SIZE + 1],
    ).fetchall()
    posts = [iso(row) for row in rows[:PAGE_SIZE]]
    return {
        "posts": posts,
        "total": total,
        "nextCursor": posts[-1]["eventId"] if len(rows) > PAGE_SIZE else None,
    }


def requested(payload):
    if not isinstance(payload, dict):
        raise ValueError("Expected a JSON object")
    ids = selection(payload.get("ids"))
    if len(ids) != len(payload["ids"]) or len(ids) > 100:
        raise ValueError("Select 1 to 100 unique post IDs")
    return ids


def snapshot(db, uid, ids):
    posts = db.execute(
        """SELECT p.post_id,p.selected_version_id,m.liked,m.bookmarked,
            ARRAY(SELECT pv.version_id FROM post_versions pv
                  WHERE pv.post_id=p.post_id ORDER BY pv.version_id) versions"""
        + POST_FROM
        + AUTHORED
        + " AND p.post_id=ANY(%s) ORDER BY p.post_id",
        (uid, ids),
    ).fetchall()
    if len(posts) != len(ids):
        return None
    objects = sorted(objects_for(db, ids), key=lambda row: row["sha256"])
    exports = db.execute(
        """SELECT DISTINCT export_id::text AS id
           FROM reading_export_posts JOIN reading_exports USING(export_id)
           WHERE post_id=ANY(%s) AND revoked_at IS NULL
             AND (expires_at IS NULL OR expires_at>clock_timestamp()) ORDER BY id""",
        (ids,),
    ).fetchall()
    return digest([uid, posts, objects, exports]), {
        **impact(objects),
        "affectedExports": len(exports),
    }


def preview(db, uid, payload):
    identifier(uid)
    ids = requested(payload)
    guard(db)
    state = snapshot(db, uid, ids)
    if not state:
        return CONFLICT
    fingerprint, totals = state
    db.execute("DELETE FROM author_cleanup_previews WHERE expires_at<=clock_timestamp()")
    proof = db.execute(
        """INSERT INTO author_cleanup_previews(author_id,selection_sha256) VALUES (%s,%s)
           RETURNING token::text,expires_at""",
        (uid, fingerprint),
    ).fetchone()
    return {
        "ids": ids,
        "token": proof["token"],
        "expiresAt": proof["expires_at"].isoformat(),
        **totals,
    }


def confirm(db, uid, payload):
    identifier(uid)
    ids = requested(payload)
    try:
        token = UUID(str(payload.get("token")))
    except ValueError:
        return CONFLICT
    guard(db)
    proof = db.execute(
        """SELECT selection_sha256 FROM author_cleanup_previews
           WHERE token=%s AND author_id=%s AND expires_at>clock_timestamp()""",
        (token, uid),
    ).fetchone()
    if not proof:
        return CONFLICT
    # A retried confirmation may read its receipt but must never delete a
    # second time, even after a deliberate release and new capture.
    previous = receipt(db, token)
    if previous:
        return previous if previous["excluded"] == ids else CONFLICT
    state = snapshot(db, uid, ids)
    if not state or state[0] != proof["selection_sha256"]:
        return CONFLICT
    return remove_posts(db, ids, token)
