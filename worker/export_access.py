"""Access control and idempotent scheduling for per-author offline copies."""

from contextlib import contextmanager

from flask import abort, g, request

from . import membership


@contextmanager
def scope(db, owner):
    if owner is None:
        yield
        return
    # The connection may also serve an unscoped worker after this operation.
    saved = db.execute(
        """SELECT current_setting('search_path') path, current_setting('xarchive.viewer',true) viewer"""
    ).fetchone()
    membership.scope(db, {"id": owner})
    try:
        yield
    finally:
        if db.info.transaction_status.name != "INERROR":
            db.execute(
                """SELECT set_config('search_path',%s,true), set_config('xarchive.viewer',%s,true)""",
                (saved["path"], saved["viewer"] or ""),
            )


def owner_id():
    return g.member["id"] if g.member else None


def selection(uid=None):
    body = request.get_json()
    allowed = {"confirm", "regenerate"} if uid is not None else {"confirm", "regenerate", "accounts"}
    if (not isinstance(body, dict) or not body.keys() <= allowed or body.get("confirm") is not True
            or type(body.get("regenerate", False)) is not bool):
        raise ValueError("请勾选作者并确认生成离线包。")
    regenerate = body.get("regenerate", False)
    if regenerate and not (g.site_user and g.site_user["role"] == "admin"):
        abort(403)
    selected = [uid] if uid is not None else body.get("accounts")
    if (not isinstance(selected, list) or not 1 <= len(selected) <= 20
            or not all(isinstance(i, str) and i.strip() and len(i) <= 64 for i in selected)):
        raise ValueError("每次请选择 1 至 20 位作者。")
    return list(dict.fromkeys(selected)), regenerate


# Only directly linked accounts and explicit single posts appear in this
# viewer's timeline. Being mentioned or quoted never grants a whole account.
VISIBLE = """e.owner_id IS NOT DISTINCT FROM %s::bigint AND
    (e.owner_id IS NULL OR EXISTS (
       SELECT FROM site_reader.timeline_events v WHERE v.owner_user_id=e.account_id))"""


def resolve(db, owner, selected):
    """Check numeric IDs as a set, without assembling profiles or counting posts."""
    from .reader import _identity

    ordered = []
    for uid in selected:
        if not uid.isascii() or not uid.isdecimal():
            condition, args = _identity("a", uid, historical=True)
            matched = db.execute("SELECT a.id FROM current_authors a WHERE " + condition, args).fetchone()
            if not matched:
                abort(404)
            uid = matched["id"]
        ordered.append(uid)
    ids = dict.fromkeys(ordered)
    found = db.execute(
        """SELECT a.id FROM current_authors a WHERE a.id=ANY(%s)
           AND (%s::bigint IS NULL OR (EXISTS (
                  SELECT FROM site_users WHERE id=site_reader.viewer() AND role='user' AND can_export)
               AND EXISTS (SELECT FROM site_reader.timeline_events WHERE owner_user_id=a.id)))""",
        (list(ids), owner),
    ).fetchall()
    if set(ids) != {r["id"] for r in found}:
        abort(404)
    return ids


def permitted(db, owner, uid):
    return owner is None or bool(db.execute(
        """SELECT 1 FROM xarchive.site_users
              WHERE id=%s AND role='user' AND can_export AND id=site_reader.viewer()
                AND EXISTS (SELECT FROM site_reader.timeline_events WHERE owner_user_id=%s)""",
        (owner, uid),
    ).fetchone())


def still_visible(db, row):
    """Recheck every included ID before disclosing a new download URL."""
    if row["owner_id"] is None:
        return True
    if not permitted(db, row["owner_id"], row["account_id"]):
        return False
    return not db.execute(
        """SELECT 1 FROM reading_export_posts rp WHERE rp.export_id=%s
             AND NOT EXISTS (SELECT FROM site_reader.timeline_events v
                             WHERE v.owner_user_id=%s AND v.displayed_post_id=rp.post_id)
             LIMIT 1""",
        (row["export_id"], row["account_id"]),
    ).fetchone()
