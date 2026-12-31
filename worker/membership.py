"""The member surface is an allowlist. Shared job control stays administrative."""

from flask import abort, request

from . import crawl, reader
from .ingest import guard, identifier


def submit(db, user, items, *, approved=False, policies=None):
    """Resolve aliases, enqueue new work and publish links under the same writer lock."""
    admin = user["role"] == "admin"
    if not (approved or admin):
        for kind, _ in items:
            if not user["canCaptureAccount" if kind == "handle" else "canCapturePost"]:
                abort(403, "请先向管理员申请对应的抓取权限。")
    guard(db)
    handles = [v for k, v in items if k == "handle"]
    posts = [v for k, v in items if k == "status"]
    known = {}
    if handles:
        for row in db.execute(
            """SELECT t.handle,t.user_id,lower(a.handle) AS alias FROM targets t
               LEFT JOIN current_authors a ON a.id=t.user_id
               WHERE t.handle=ANY(%s) OR lower(a.handle)=ANY(%s)""",
            (handles, handles),
        ):
            if row["alias"]:
                known.setdefault(row["alias"], row["user_id"])
            known[row["handle"]] = row["user_id"]
    blocked = set()
    saved = set()
    if posts:
        blocked = {
            r["post_id"]
            for r in db.execute(
                "SELECT post_id FROM exclusions WHERE post_id=ANY(%s)", (posts,)
            )
        }
        saved = {
            r["post_id"]
            for r in db.execute(
                "SELECT post_id FROM posts WHERE post_id=ANY(%s) AND NOT is_stub AND selected_version_id IS NOT NULL",
                (posts,),
            )
        }
    links = set()
    pending = []
    excluded = 0
    for kind, target in items:
        if kind == "status" and target in blocked:
            excluded += 1
            continue
        if (kind, target) in links:
            continue
        links.add((kind, target))
        available = known if kind == "handle" else saved
        if target not in available:
            pending.append((kind, target))
    counts = crawl.enqueue(db, pending, policies=policies) if pending else {"added": 0, "queued": 0}
    if links:
        with db.cursor() as cur:
            cur.executemany(
                """INSERT INTO site_links(owner_id,kind,target,x_uid) VALUES (%s,%s,%s,%s)
                   ON CONFLICT (owner_id,kind,target) DO UPDATE
                   SET x_uid=coalesce(site_links.x_uid,excluded.x_uid)""",
                [
                    (
                        user["id"],
                        kind,
                        target,
                        known.get(target) if kind == "handle" else None,
                    )
                    for kind, target in sorted(links)
                ],
            )
    created = counts["added"] + counts["queued"]
    linked = len(links) - created
    return {
        "queued": counts["queued"] if admin else created,
        "added": counts["added"] if admin else 0,
        "linked": linked,
        "duplicates": len(items) - excluded - created,
        "excluded": excluded,
    }


def mine(db, user):
    rows = db.execute(
        """SELECT l.kind,l.target,
           CASE WHEN NOT access.restricted THEN coalesce(l.x_uid,p.author_user_id) END AS uid,
           CASE WHEN access.restricted THEN 'restricted'
           WHEN p.selected_version_id IS NOT NULL OR l.x_uid IS NOT NULL THEN 'linked'
           WHEN t.state IN ('disabled','paused','dead_letter')
             OR (l.kind='status' AND EXISTS(SELECT FROM exclusions WHERE post_id=l.target))
             OR (l.kind='status' AND (SELECT state FROM jobs WHERE job_type='status'
                AND payload->>'id'=l.target ORDER BY updated_at DESC LIMIT 1) IN ('paused','dead_letter'))
           THEN 'failed' ELSE 'pending' END AS state
           FROM site_links l
           LEFT JOIN targets t ON l.kind='handle' AND t.handle=l.target
           LEFT JOIN xarchive.posts p ON l.kind='status' AND p.post_id=l.target AND NOT p.is_stub
           CROSS JOIN LATERAL (SELECT site_reader.restricted(l.owner_id,
               coalesce(l.x_uid,p.author_user_id),p.post_id) AS restricted) access
           LEFT JOIN site_marks m ON l.owner_id=m.owner_id AND l.kind='status' AND m.post_id=l.target
           WHERE l.owner_id=%s AND m.hidden IS NOT TRUE
           ORDER BY l.created_at DESC,l.kind,l.target""",
        (user["id"],),
    ).fetchall()
    # Resolve each visible author once for the entire list. Reuse the same
    # restricted profile and avatar views as the reader, even for status links.
    uids = {row["uid"] for row in rows if row["uid"] and row["state"] == "linked"}
    if uids:
        scope(db, user)
        authors = {
            author["id"]: author
            for author in db.execute(
                """SELECT a.id,a.handle,a.name,profile_media(a.id,'avatar') avatar,
                          a.profile->'verification' AS verification,
                          EXISTS (SELECT FROM protected_authors WHERE user_id=a.id) AS protected
                   FROM current_authors a WHERE a.id=ANY(%s)""",
                (list(uids),),
            )
        }
        for author in authors.values():
            author["profile"] = {"verification": author.pop("verification")}
        for row in rows:
            if row["state"] == "linked" and row["uid"] in authors:
                row["author"] = authors[row["uid"]]
    return {"items": rows}


def scope(db, user):
    # SET LOCAL lasts only until this transaction ends, including a rollback.
    # Validate the active schema instead of falling through to the global tables.
    row = db.execute(
        """WITH scoped AS MATERIALIZED (
               SELECT set_config('search_path','site_reader,xarchive,public',true),
                      set_config('xarchive.viewer',%s,true)
           ) SELECT current_schema() AS name FROM scoped""",
        (str(user["id"]),),
    ).fetchone()
    if row["name"] != "site_reader":
        abort(503)


def accounts(db, limit):
    rows = db.execute(
        reader.ACCOUNT_SELECT
        + """
        WHERE a.id IN (SELECT uid FROM subjects)
            OR EXISTS(SELECT 1 FROM site_links l JOIN posts p ON p.post_id=l.target
             WHERE l.owner_id=site_reader.viewer() AND l.kind='status' AND p.author_user_id=a.id)
        ORDER BY count DESC,a.id LIMIT %s""",
        (limit,),
    )
    return [reader.account_status(row) for row in rows]


def status(db):
    totals = db.execute("""
        SELECT (SELECT count(*) FROM posts) AS posts,
               (SELECT count(*) FROM current_authors) AS accounts,
               count(*) AS "discoveredMedia",
               count(*) FILTER(WHERE state='verified') AS "verifiedMedia"
        FROM media_variants WHERE state<>'not_selected'""").fetchone()
    return {
        **totals,
        "jobs": [],
        "targets": [],
        "coverage": [],
        "paidSearchConfigured": False,
    }


def mark(db, pid, data):
    row = db.execute(
        """INSERT INTO site_marks(owner_id,post_id,liked,bookmarked)
           SELECT site_reader.viewer(),p.post_id,coalesce(%s,false),coalesce(%s,false)
             FROM posts p WHERE p.post_id=%s
           ON CONFLICT(owner_id,post_id) DO UPDATE
           SET liked=coalesce(%s,site_marks.liked),bookmarked=coalesce(%s,site_marks.bookmarked)
           WHERE NOT site_marks.hidden RETURNING liked,bookmarked""",
        (
            data.get("liked"),
            data.get("bookmarked"),
            identifier(pid),
            data.get("liked"),
            data.get("bookmarked"),
        ),
    ).fetchone()
    return row or abort(404)


def remove_post(db, pid):
    row = db.execute(
        """INSERT INTO site_marks(owner_id,post_id,hidden)
        SELECT site_reader.viewer(),post_id,true FROM posts WHERE post_id=%s
        ON CONFLICT (owner_id,post_id) DO UPDATE SET hidden=true,liked=false,bookmarked=false
        RETURNING post_id""",
        (identifier(pid),),
    ).fetchone()
    return {"excluded": row["post_id"]} if row else abort(404)


def remove_media(db, vid):
    row = db.execute(
        """INSERT INTO site_hidden_media(owner_id,variant_id)
        SELECT site_reader.viewer(),mv.variant_id FROM media_variants mv
        JOIN media_slots s USING(slot_id) WHERE mv.variant_id=%s AND s.post_version_id IS NOT NULL
        ON CONFLICT DO NOTHING RETURNING variant_id""",
        (vid,),
    ).fetchone()
    return {"removed": str(vid)} if row else abort(404)


def check_access(user):
    if user["role"] == "admin":
        return
    if request.blueprint == "reading_exports" and user.get("canExport"):
        return
    if request.endpoint in {
        "feed",
        "all_accounts",
        "account",
        "author_alias",
        "author_history",
        "detail",
        "marks",
        "status",
        "polls",
        "media_status",
        "media",
        "my_archive",
        "bindings",
        "crawl_batch",
        "crawl_preview",
        "target",
        "capture",
    }:
        return
    if request.endpoint == "remove" and user["canDeletePost"]:
        return
    if request.endpoint == "remove_media" and user["canDeleteMedia"]:
        return
    abort(403)


def bindings(db, user, payload):
    admin = user["role"] == "admin"
    message = ""
    summary = None
    if payload is not None:
        guard(db)
        if set(payload) == {"handle"}:
            kind, name = crawl.parse_item(payload["handle"])
            if kind != "handle":
                raise ValueError("请填写自己的 X 主页或用户名。")
            allowed = admin or user["canCaptureAccount"]
            previous = db.execute(
                "SELECT state FROM site_bindings WHERE owner_id=%s AND handle=%s",
                (user["id"], name),
            ).fetchone()
            if previous and previous["state"] == "approved":
                message = "这个账号已保存，资料可用后可在“同步的 X 账号”中选用。"
            else:
                if (
                    not allowed
                    and (not previous or previous["state"] != "pending")
                    and db.execute(
                        "SELECT count(*) n FROM site_bindings WHERE owner_id=%s AND state='pending'",
                        (user["id"],),
                    ).fetchone()["n"]
                    >= 5
                ):
                    raise ValueError("请先等待已有申请审批。")
                db.execute(
                    """INSERT INTO site_bindings(owner_id,handle,state,decided_at)
                       VALUES (%s,%s,%s,CASE WHEN %s THEN now() END)
                       ON CONFLICT (owner_id,handle) DO UPDATE SET
                       state=excluded.state,requested_at=now(),decided_at=excluded.decided_at""",
                    (user["id"], name, "approved" if allowed else "pending", allowed),
                )
                if allowed:
                    summary = submit(db, user, [(kind, name)])
                    message = (
                        "已保存账号，正在关联已有归档。"
                        if summary["linked"]
                        else "账号已保存，抓取已排队。"
                    )
                else:
                    message = "申请已提交，等待管理员批准。"
        elif set(payload) == {"id", "approve"} and type(payload["approve"]) is bool:
            if not admin:
                abort(403)
            if type(payload["id"]) is not int or not 0 < payload["id"] < 2**63:
                abort(400)
            row = db.execute(
                """UPDATE site_bindings SET state=%s,decided_at=now()
                   WHERE id=%s AND state='pending' RETURNING owner_id,handle""",
                ("approved" if payload["approve"] else "declined", payload["id"]),
            ).fetchone()
            if not row:
                abort(409)
            if payload["approve"]:
                summary = submit(
                    db,
                    {"id": row["owner_id"], "role": "user"},
                    [("handle", row["handle"])],
                    approved=True,
                )
                message = (
                    "已批准，数据关联中。"
                    if summary["linked"]
                    else "已批准，抓取已排队。"
                )
            else:
                message = "已拒绝申请。"
        else:
            abort(400)
    items = db.execute(
        """SELECT b.id,b.handle,b.state,
           CASE WHEN NOT access.restricted THEN l.x_uid END AS uid,
           CASE WHEN access.restricted THEN 'restricted'
                WHEN l.x_uid IS NOT NULL THEN 'linked'
                WHEN t.state IN ('paused','disabled','dead_letter') THEN 'failed'
                ELSE 'pending' END AS availability
           FROM site_bindings b LEFT JOIN site_links l
           ON l.owner_id=b.owner_id AND l.kind='handle' AND l.target=b.handle
           LEFT JOIN targets t ON t.handle=l.target
           CROSS JOIN LATERAL (SELECT site_reader.restricted(b.owner_id,l.x_uid,NULL) AS restricted) access
           WHERE b.owner_id=%s ORDER BY b.requested_at DESC""",
        (user["id"],),
    ).fetchall()
    inbox = (
        db.execute(
            """SELECT b.id,b.handle,u.username FROM site_bindings b JOIN site_users u ON u.id=b.owner_id
           WHERE b.state='pending' ORDER BY b.requested_at LIMIT 100"""
        ).fetchall()
        if admin
        else []
    )
    return {"items": items, "requests": inbox, "message": message}, summary
