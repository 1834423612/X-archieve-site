"""Author and explicit selection cleanup with scoped proofs and deletion receipts."""

import re
from uuid import UUID

from .deletions import impact, objects_for, receipt, remove_posts, selection
from .ingest import digest, guard, identifier, string
from .reader import POST_FROM, POST_SELECT, iso

# Scope both the list and the write to the author's own non-repost events.
AUTHORED = """ WHERE p.author_user_id=%s AND e.owner_user_id=p.author_user_id
    AND e.event_kind<>'repost' AND e.dedupe_key='post:'||p.post_id AND NOT p.is_stub"""
# A real post can be archived through another user's repost or a quoted context
# without an event on the author's timeline. Project one row per post, not one
# per repost. Use a stable post ID for the listing key, never a wrapper's ID.
ARCHIVED_FROM = """
    FROM posts p JOIN post_versions v ON v.version_id=p.selected_version_id
    LEFT JOIN current_authors a ON a.id=p.author_user_id
    LEFT JOIN marks m ON m.post_id=p.post_id
    CROSS JOIN LATERAL (SELECT a.id,a.name,a.handle,a.profile) o
    CROSS JOIN LATERAL (
        SELECT p.post_id AS event_id,p.first_observed_at,p.source_created_at AS event_at,
            CASE WHEN v.raw_post->>'kind'='reply' OR EXISTS (
                SELECT FROM post_relations r WHERE r.source_post_id=p.post_id AND r.relation_type='reply_to'
            ) THEN 'reply' ELSE 'original' END AS event_kind
    ) e"""
ARCHIVED = """ WHERE p.author_user_id=%s AND NOT p.is_stub
    AND NOT EXISTS(SELECT FROM exclusions x WHERE x.post_id=p.post_id)"""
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


def list_posts(db, uid, args, *, archived=False):
    kind = args.get("kind") or "all"
    if kind not in FILTERS:
        raise ValueError("Unknown cleanup filter")
    source = ARCHIVED_FROM if archived else POST_FROM
    where = (ARCHIVED if archived else AUTHORED) + FILTERS[kind]
    params = [identifier(uid)]
    if query := string(args.get("q", ""), 200).strip():
        where += """ AND strpos(lower(concat_ws(' ',p.post_id,v.full_text,
                    v.rich_text->>'article')),lower(%s))>0"""
        params.append(query)
    total = db.execute("SELECT count(*) n" + source + where, params).fetchone()["n"]
    ordering = "length(e.event_id) DESC,e.event_id DESC" if archived else "e.event_id DESC"
    if cursor := args.get("cursor"):
        if archived:
            value = identifier(cursor)
            where += " AND (length(e.event_id),e.event_id)<(%s,%s)"
            params.extend((len(value), value))
        else:
            value = int(identifier(cursor))
            if not 0 < value <= 2**63 - 1:
                raise ValueError("Invalid cleanup cursor")
            where += " AND e.event_id<%s"
            params.append(value)
    rows = db.execute(
        POST_SELECT.removesuffix(POST_FROM) + source + where + " ORDER BY " + ordering + " LIMIT %s",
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


def _selection_snapshot(db, ids):
    # Bind every version and its media (including pending variants) without
    # copying raw archive content or signed URLs into the preview table.
    posts = db.execute(
        """SELECT p.post_id,p.author_user_id,p.selected_version_id,p.availability,
            p.source_created_at::text,a.handle,a.name,m.liked,m.bookmarked,
            ARRAY(SELECT encode(sha256(convert_to(to_jsonb(v)::text,'UTF8')),'hex')
                  FROM post_versions v WHERE v.post_id=p.post_id ORDER BY v.version_id) versions,
            ARRAY(SELECT encode(sha256(convert_to(jsonb_build_array(s,mv)::text,'UTF8')),'hex')
                  FROM post_versions v JOIN media_slots s ON s.post_version_id=v.version_id
                  LEFT JOIN media_variants mv USING(slot_id)
                  WHERE v.post_id=p.post_id ORDER BY s.slot_id,mv.variant_id) media,
            ARRAY(SELECT r.relation_type||':'||r.target_post_id FROM post_relations r
                  WHERE r.source_post_id=p.post_id ORDER BY r.relation_type,r.target_post_id) relations
        FROM posts p JOIN post_versions chosen ON chosen.version_id=p.selected_version_id
        LEFT JOIN current_authors a ON a.id=p.author_user_id
        LEFT JOIN marks m ON m.post_id=p.post_id
        WHERE p.post_id=ANY(%s) AND NOT p.is_stub
            AND NOT EXISTS(SELECT FROM exclusions x WHERE x.post_id=p.post_id)
        ORDER BY p.post_id""",
        (ids,),
    ).fetchall()
    if len(posts) != len(ids):
        return None
    objects = sorted(objects_for(db, ids), key=lambda row: row["sha256"])
    exports = db.execute(
        """SELECT e.export_id::text,e.account_id,e.expires_at::text,array_agg(p.post_id ORDER BY p.post_id) members
           FROM reading_export_posts p JOIN reading_exports e USING(export_id)
           WHERE p.post_id=ANY(%s) AND e.revoked_at IS NULL
             AND (e.expires_at IS NULL OR e.expires_at>clock_timestamp())
           GROUP BY e.export_id ORDER BY e.export_id""",
        (ids,),
    ).fetchall()
    return digest(["selection", posts, objects, exports]), {
        **impact(objects),
        "affectedExports": len(exports),
    }


def _selected_ids(payload, *, confirm=False):
    expected = {"ids", "token"} if confirm else {"ids"}
    if not isinstance(payload, dict) or set(payload) != expected:
        raise ValueError("Expected only the selected IDs and, for confirmation, the preview token")
    return requested(payload)


def preview_selection(db, payload):
    ids = _selected_ids(payload)
    guard(db)
    state = _selection_snapshot(db, ids)
    if not state:
        return CONFLICT
    fingerprint, totals = state
    db.execute("DELETE FROM selection_cleanup_previews WHERE expires_at<=clock_timestamp()")
    proof = db.execute(
        """INSERT INTO selection_cleanup_previews(selection_sha256) VALUES (%s)
           RETURNING token,expires_at""",
        (fingerprint,),
    ).fetchone()
    return {"ids": ids, "token": proof["token"], "expiresAt": proof["expires_at"].isoformat(), **totals}


def confirm_selection(db, payload):
    ids = _selected_ids(payload, confirm=True)
    token = payload["token"]
    if not isinstance(token, str) or not re.fullmatch(r"selection\.[0-9a-f-]{36}", token):
        return CONFLICT
    guard(db)
    proof = db.execute(
        """SELECT operation_id,d.post_ids AS previous FROM selection_cleanup_previews p
           LEFT JOIN deletion_operations d USING(operation_id)
           WHERE p.token=%s AND p.expires_at>clock_timestamp()""",
        (token,),
    ).fetchone()
    if not proof:
        return CONFLICT
    if proof["previous"] is not None:
        return receipt(db, proof["operation_id"]) if proof["previous"] == ids else CONFLICT
    state = _selection_snapshot(db, ids)
    # A large selection can take time to verify. Recheck the deadline at the
    # point of authorization, still under the same guard as the journal write.
    if not state or not db.execute(
        """SELECT 1 FROM selection_cleanup_previews
           WHERE token=%s AND operation_id=%s AND selection_sha256=%s AND expires_at>clock_timestamp()""",
        (token, proof["operation_id"], state[0]),
    ).fetchone():
        return CONFLICT
    return remove_posts(db, ids, proof["operation_id"])
