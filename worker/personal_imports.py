"""Private, user-supplied X exports. No reads or writes to the shared crawler."""

import re
from datetime import UTC, datetime

from flask import Blueprint, abort, g, request
from psycopg.types.json import Jsonb

from .database import connect

imports = Blueprint("personal_imports", __name__, url_prefix="/api/personal")
KINDS = ("post", "like", "bookmark")
PAGE_SIZE = 30


@imports.before_request
def signed_in():
    user = g.get("site_user")
    if not user or type(user.get("id")) is not int or user["id"] <= 0:
        abort(401)


def _identifier(value):
    if not isinstance(value, str) or not re.fullmatch("[1-9][0-9]{0,19}", value):
        abort(400)
    return value


def _text(value, limit):
    if not isinstance(value, str) or len(value) > limit or re.search(r"[\x00\ud800-\udfff]", value):
        abort(400)
    return value


def _timestamp(value):
    if value is None:
        return None
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-9]{2})",
        value,
    ):
        abort(400)
    try:
        return datetime.fromisoformat(value).astimezone(UTC).isoformat()
    except (ValueError, OverflowError):
        abort(400)


def _query(fields):
    if set(request.args) - set(fields) or any(len(request.args.getlist(k)) != 1 for k in request.args):
        abort(400)
    return request.args


@imports.post("/import")
def import_entries():
    data = request.get_json(silent=True)
    if request.args or not isinstance(data, dict) or set(data) != {"uid", "handle", "name", "entries"}:
        abort(400)
    owner, uid = g.site_user["id"], _identifier(data["uid"])
    handle = _text(data["handle"], 15)
    name = _text(data["name"], 100).strip()
    if not name or not re.fullmatch("[a-zA-Z0-9_]+", handle):
        abort(400)
    if not isinstance(data["entries"], list) or len(data["entries"]) > 200:
        abort(400)
    unique = {}
    for row in data["entries"]:
        if (
            not isinstance(row, dict)
            or set(row) != {"kind", "id", "text", "createdAt"}
            or row["kind"] not in KINDS
        ):
            abort(400)
        pid = _identifier(row["id"])
        unique[row["kind"], pid] = {
            "kind": row["kind"],
            "post_id": pid,
            "body": _text(row["text"], 32768),
            "published_at": _timestamp(row["createdAt"]),
        }
    with connect() as db:
        # The account upsert serializes overlapping batches from this owner.
        db.execute(
            """INSERT INTO site_import_accounts(owner_id, uid, handle, name)
               VALUES (%s,%s,%s,%s) ON CONFLICT (owner_id, uid) DO UPDATE
               SET handle=excluded.handle, name=excluded.name""",
            (owner, uid, handle, name),
        )
        return db.execute(
            """WITH changed AS (
                   INSERT INTO site_import_entries AS e (owner_id,uid,kind,post_id,body,published_at)
                   SELECT %s,%s,kind,post_id,body,published_at
                   FROM jsonb_to_recordset(%s) AS batch(kind text,post_id text,body text,published_at timestamptz)
                   ON CONFLICT (owner_id,uid,kind,post_id) DO UPDATE
                   SET body=excluded.body,published_at=excluded.published_at
                   WHERE (e.body,e.published_at) IS DISTINCT FROM (excluded.body,excluded.published_at)
                   RETURNING owner_id,uid,kind,post_id)
               SELECT count(*) FILTER (WHERE old.post_id IS NULL) AS added, count(old.post_id) AS updated
               FROM changed LEFT JOIN site_import_entries old USING (owner_id,uid,kind,post_id)""",
            (owner, uid, Jsonb(list(unique.values()))),
        ).fetchone()


@imports.get("/library")
def library():
    args = _query(("uid", "kind", "page", "q"))
    uid = _identifier(args["uid"]) if args.get("uid") else None
    kind, page = args.get("kind", "post"), args.get("page", "1")
    q = _text(args.get("q", ""), 200).strip()
    if kind not in KINDS or not re.fullmatch("[1-9][0-9]{0,6}", page):
        abort(400)
    owner = g.site_user["id"]
    with connect() as db:
        accounts = db.execute(
            "SELECT uid,handle,name FROM site_import_accounts WHERE owner_id=%s ORDER BY linked_at,uid",
            (owner,),
        ).fetchall()
        result = {"accounts": accounts, "entries": [], "total": 0, "pageSize": PAGE_SIZE}
        if not accounts:
            return result
        uid = uid or accounts[0]["uid"]
        where = " FROM site_import_entries WHERE owner_id=%s AND uid=%s AND kind=%s"
        params = [owner, uid, kind]
        if q:
            where += " AND strpos(lower(body),lower(%s)) > 0"
            params.append(q)
        result["total"] = db.execute("SELECT count(*) AS n" + where, params).fetchone()["n"]
        entries = db.execute(
            "SELECT kind,post_id AS id,body AS text,published_at"
            + where
            + " ORDER BY published_at DESC NULLS LAST,length(post_id) DESC,post_id DESC LIMIT %s OFFSET %s",
            [*params, PAGE_SIZE, (int(page) - 1) * PAGE_SIZE],
        ).fetchall()
        for entry in entries:
            stamp = entry.pop("published_at")
            entry["createdAt"] = stamp.isoformat().replace("+00:00", "Z") if stamp else None
            entry["media"] = []
        result["entries"] = entries
        return result
