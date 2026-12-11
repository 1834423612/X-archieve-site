import base64
import json
from datetime import date

from .ingest import identifier, timestamp

POST_FROM = """  FROM timeline_events e JOIN posts p ON p.post_id=e.displayed_post_id JOIN post_versions v ON v.version_id=p.selected_version_id
  LEFT JOIN current_authors a ON a.id=p.author_user_id LEFT JOIN current_authors o ON o.id=e.owner_user_id LEFT JOIN marks m ON m.post_id=p.post_id"""

POST_SELECT = (
    """SELECT p.post_id id,p.source_created_at AS "createdAt",v.full_text AS text,v.rich_text->>'article' article,
  jsonb_build_object('id',a.id,'handle',a.handle,'name',coalesce(a.name,a.handle,a.id,'作者未知'),'bio',a.bio,'avatar',profile_media(a.id,'avatar')) author,
  jsonb_build_object('id',o.id,'handle',o.handle,'name',coalesce(o.name,o.handle,o.id)) owner,
  e.event_kind kind,e.event_at AS "eventAt",e.event_id::text AS "eventId",
  coalesce(m.liked,false) liked,coalesce(m.bookmarked,false) bookmarked,
  (SELECT target_post_id FROM post_relations WHERE source_post_id=p.post_id AND relation_type='quote_of' LIMIT 1) AS "quoteId",
  (SELECT target_post_id FROM post_relations WHERE source_post_id=p.post_id AND relation_type='reply_to' LIMIT 1) AS "replyTo",
  coalesce((SELECT jsonb_agg(jsonb_build_object('id',mv.variant_id::text,'kind',CASE WHEN s.media_kind='animated_gif' THEN 'video' ELSE s.media_kind END,
    'alt',s.alt_text,'url',CASE WHEN mv.state='verified' AND EXISTS(SELECT 1 FROM object_replicas r WHERE r.object_sha256=mv.object_sha256 AND r.state='verified' AND NOT retired)
    THEN '/api/media/'||mv.variant_id END) ORDER BY s.slot_index) FROM media_slots s JOIN media_variants mv USING(slot_id)
    WHERE s.post_version_id=v.version_id AND mv.state<>'not_selected'),'[]') media
"""
    + POST_FROM
)
ORDER = " ORDER BY e.event_at DESC NULLS LAST,e.event_id DESC"


def iso(row):
    for name in ("eventAt", "createdAt", "observedAt", "updatedAt", "lastSuccess"):
        if row.get(name) is not None:
            row[name] = row[name].isoformat()
    return row


def feed(db, args):
    clauses = ["true"]
    params = []

    def clause(sql, *values):
        clauses.append(sql)
        params.extend(values)

    if query := args.get("q"):
        clause(
            "strpos(lower(concat_ws(' ',v.full_text,v.rich_text->>'article',a.name,a.handle)),lower(%s))>0",
            query[:1000],
        )
    if author := args.get("author"):
        clause("(a.id=%s OR lower(a.handle)=lower(%s))", author, author.lstrip("@"))
    if owner := args.get("owner"):
        clause("(o.id=%s OR lower(o.handle)=lower(%s))", owner, owner.lstrip("@"))
    kind = args.get("kind")
    if kind in ("original", "reply", "repost"):
        clause("e.event_kind=%s", kind)
    elif kind == "media":
        clause(
            "EXISTS(SELECT 1 FROM media_slots s JOIN media_variants mv USING(slot_id) WHERE post_version_id=v.version_id AND mv.state<>'not_selected')"
        )
    elif kind == "article":
        clause("v.rich_text->>'article' IS NOT NULL")
    if args.get("collection") in ("liked", "bookmarked"):
        clause("m." + args["collection"])
    for key, op in (("since", ">="), ("until", "<")):
        if value := args.get(key):
            day = date.fromisoformat(value)
            clause(
                "e.event_at " + op + " %s::date" + (" + interval '1 day'" if key == "until" else ""), day
            )
    sort = args.get("sort", "latest")
    if sort not in ("oldest", "latest"):
        raise ValueError("Unknown feed order")
    ascending = sort == "oldest"
    op = ">" if ascending else "<"
    order = " ORDER BY e.event_at ASC NULLS LAST,e.event_id ASC" if ascending else ORDER
    total = db.execute(
        "SELECT count(*) AS n " + POST_FROM + " WHERE " + " AND ".join(clauses), params
    ).fetchone()["n"]
    if cursor := args.get("cursor"):
        try:
            point, uid, cursor_sort = json.loads(base64.urlsafe_b64decode(cursor))
            if cursor_sort != sort:
                raise ValueError("Cursor sort mismatch")
            identifier(uid)
            if point is None:
                clause("e.event_at IS NULL AND e.event_id" + op + "%s", int(uid))
            else:
                clause(
                    "((e.event_at,e.event_id)" + op + "(%s::timestamptz,%s) OR e.event_at IS NULL)",
                    timestamp(point),
                    int(uid),
                )
        except Exception as exc:
            raise ValueError("Invalid feed cursor") from exc
    rows = [
        iso(row)
        for row in db.execute(
            POST_SELECT + " WHERE " + " AND ".join(clauses) + order + " LIMIT 41", params
        ).fetchall()
    ]
    cursor = None
    if len(rows) > 40:
        rows.pop()
        cursor = base64.urlsafe_b64encode(
            json.dumps([rows[-1]["eventAt"], rows[-1]["eventId"], sort]).encode()
        ).decode()
    return {"posts": rows, "nextCursor": cursor, "total": total}


def detail(db, pid):
    post = db.execute(
        POST_SELECT + " WHERE p.post_id=%s ORDER BY (e.event_kind='repost'),e.event_id LIMIT 1", (pid,)
    ).fetchone()
    if not post:
        return None
    replies = db.execute(
        POST_SELECT
        + """ WHERE EXISTS(SELECT 1 FROM post_relations r WHERE r.source_post_id=p.post_id
        AND r.target_post_id=%s AND relation_type='reply_to')"""
        + ORDER
        + " LIMIT 100",
        (pid,),
    ).fetchall()
    versions = db.execute(
        'SELECT full_text AS text,observed_at AS "observedAt" FROM post_versions WHERE post_id=%s ORDER BY version_id DESC',
        (pid,),
    ).fetchall()
    return {"post": iso(post), "replies": list(map(iso, replies)), "versions": list(map(iso, versions))}


ACCOUNT_SELECT = """SELECT a.id,a.handle,coalesce(a.name,a.handle,a.id) name,a.bio,profile_media(a.id,'avatar') avatar,profile_media(a.id,'banner') banner,
    (SELECT count(DISTINCT displayed_post_id)::int FROM timeline_events WHERE owner_user_id=a.id) count FROM current_authors a"""


def accounts(db, uid=None):
    if uid is None:
        return db.execute(ACCOUNT_SELECT + " ORDER BY lower(a.handle) NULLS LAST,a.id").fetchall()
    return db.execute(
        ACCOUNT_SELECT
        + """ WHERE a.id=%s OR lower(a.handle)=lower(%s) OR a.id=(
        SELECT user_id FROM handle_history WHERE normalized_handle=lower(%s) ORDER BY last_observed_at DESC LIMIT 1)
        ORDER BY (a.id=%s) DESC,(lower(a.handle)=lower(%s)) DESC NULLS LAST LIMIT 1""",
        (uid, uid, uid, uid, uid),
    ).fetchone()
