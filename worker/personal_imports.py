"""Private, user-supplied X exports. No reads or writes to the shared crawler."""

import hashlib
import os
import re
import secrets
import stat
import struct
import zlib
from datetime import UTC, datetime

from flask import Blueprint, abort, g, request, send_file
from PIL import Image, ImageSequence
from psycopg.types.json import Jsonb
from werkzeug.exceptions import NotFound

from .database import ROOT, connect
from .video import probe_video

imports = Blueprint("personal_imports", __name__, url_prefix="/api/personal")
KINDS = ("post", "like", "bookmark")
PAGE_SIZE = 30
MAX_CHUNK = 4 * 1024**2
MAX_FILE = 512 * 1024**2
MAX_USER_BYTES = 10 * 1024**3
IMAGE_FORMATS = {"JPEG": "image/jpeg", "PNG": "image/png", "GIF": "image/gif", "WEBP": "image/webp"}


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
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
        r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])",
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
    receipt = hashlib.sha256(request.get_data()).digest()
    with connect() as db:
        # The account upsert serializes overlapping batches from this owner.
        db.execute(
            """INSERT INTO site_import_accounts(owner_id, uid, handle, name)
               VALUES (%s,%s,%s,%s) ON CONFLICT (owner_id, uid) DO UPDATE
               SET handle=excluded.handle, name=excluded.name, import_completed=false,
                   import_updated_at=clock_timestamp()""",
            (owner, uid, handle, name),
        )
        return db.execute(
            """WITH changed AS (
                   INSERT INTO site_import_entries AS e (owner_id,uid,kind,post_id,body,published_at,batch_hash,batch_count)
                   SELECT %s,%s,kind,post_id,body,published_at,%s,%s
                   FROM jsonb_to_recordset(%s) AS batch(kind text,post_id text,body text,published_at timestamptz)
                   ON CONFLICT (owner_id,uid,kind,post_id) DO UPDATE
                   SET body=excluded.body,published_at=excluded.published_at,
                       batch_hash=excluded.batch_hash,batch_count=excluded.batch_count
                   WHERE e.batch_hash IS DISTINCT FROM excluded.batch_hash
                   RETURNING owner_id,uid,kind,post_id,body,published_at)
               SELECT count(*) FILTER (WHERE old.post_id IS NULL) AS added,
                      count(old.post_id) FILTER (WHERE (old.body,old.published_at)
                          IS DISTINCT FROM (changed.body,changed.published_at)) AS updated
               FROM changed LEFT JOIN site_import_entries old USING (owner_id,uid,kind,post_id)""",
            (owner, uid, receipt, len(unique), Jsonb(list(unique.values()))),
        ).fetchone()


def _digest(value):
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value):
        abort(400)
    return value


def _present(path, size):
    try:
        info = path.lstat()
        return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size == size
    except FileNotFoundError:
        return False


@imports.post("/import/progress")
def import_progress():
    data = request.get_json(silent=True)
    if (request.args or not isinstance(data, dict) or set(data) - {"uid", "handle", "name", "batches", "media"}
            or not all(isinstance(data.get(k), list) and len(data[k]) <= 200 for k in ("batches", "media"))):
        abort(400)
    owner, uid = g.site_user["id"], _identifier(data.get("uid"))
    receipts = [bytes.fromhex(_digest(value)) for value in data["batches"]]
    handle = _text(data.get("handle", ""), 15)
    name = _text(data.get("name", ""), 100).strip()
    for entry in data["media"]:
        if (not isinstance(entry, dict) or set(entry) != {"post", "slot"}
                or type(entry["slot"]) is not int or entry["slot"] not in range(4)):
            abort(400)
        _identifier(entry["post"])
    result = {"batches": [], "media": []}
    with connect() as db:
        if receipts:
            result["batches"] = [row["digest"] for row in db.execute(
                """SELECT encode(batch_hash,'hex') AS digest
                   FROM site_import_entries JOIN site_import_accounts USING(owner_id,uid)
                   WHERE owner_id=%s AND uid=%s AND handle=%s AND name=%s AND batch_hash=ANY(%s)
                   GROUP BY batch_hash HAVING count(*)=max(batch_count)""",
                (owner, uid, handle, name, receipts),
            )]
        if not data["media"]:
            return result
        slots = db.execute(
            """SELECT post_id, m.slot,object_id,size_bytes,upload_hash,pending_hash,pending_total,received,zip_crc32
               FROM jsonb_to_recordset(%s) AS keys(post text,slot smallint)
               JOIN site_import_media m ON (m.owner_id,m.uid,m.post_id,m.slot)=(%s,%s,keys.post,keys.slot)""",
            (Jsonb(data["media"]), owner, uid),
        ).fetchall()
    folder = _folder(owner)
    for row in slots:
        post, slot = row["post_id"], row["slot"]
        record = {"post": post, "slot": slot}
        if row["pending_hash"] and _present(folder / f"{uid}-{post}-{slot}.part", row["pending_total"]):
            result["media"].append(dict(record, upload=row["pending_hash"], complete=False,
                                        received=sorted(map(int, row["received"]))))
        elif row["upload_hash"] and _present(folder / row["object_id"], row["size_bytes"]):
            result["media"].append(dict(record, upload=row["upload_hash"], complete=True,
                                        size=row["size_bytes"], crc32=row["zip_crc32"], received=[]))
    return result


@imports.get("/import/checkpoint")
def checkpoint():
    _query(())
    with connect() as db:
        row = db.execute(
            """WITH recent AS (
                   SELECT owner_id,uid,handle,import_completed,
                          coalesce(import_updated_at,linked_at) AS stamp
                   FROM site_import_accounts WHERE owner_id=%s
                   ORDER BY stamp DESC,uid LIMIT 1
               )
               SELECT uid,handle,(import_completed AND stats."partialBytes"=0) AS completed,stamp,
                      (SELECT count(*) FROM site_import_entries WHERE owner_id=r.owner_id AND uid=r.uid) AS records,
                      stats.*
               FROM recent r CROSS JOIN LATERAL (
                   SELECT count(object_id) AS files,coalesce(sum(size_bytes),0)::bigint AS bytes,
                          coalesce(sum(pending_size),0)::bigint AS "partialBytes"
                   FROM site_import_media WHERE owner_id=r.owner_id AND uid=r.uid
               ) stats""", (g.site_user["id"],),
        ).fetchone()
    if row:
        row["updatedAt"] = row.pop("stamp").isoformat()
    return {"resume": row}


@imports.post("/import/complete")
def import_complete():
    data = request.get_json(silent=True)
    if request.args or not isinstance(data, dict) or set(data) != {"uid"}:
        abort(400)
    with connect() as db:
        if not db.execute("""UPDATE site_import_accounts SET import_completed=true,import_updated_at=clock_timestamp()
                WHERE owner_id=%s AND uid=%s""", (g.site_user["id"], _identifier(data["uid"]))).rowcount:
            abort(404)
    return {"complete": True}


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
        if kind == "post" and entries:
            by_id = {entry["id"]: entry for entry in entries}
            for row in db.execute(
                """SELECT post_id,slot,mime FROM site_import_media
                   WHERE owner_id=%s AND uid=%s AND post_id=ANY(%s) AND object_id IS NOT NULL
                   ORDER BY slot""",
                (owner, uid, list(by_id)),
            ):
                pid = row["post_id"]
                by_id[pid]["media"].append(
                    {
                        "kind": row["mime"].split("/")[0],
                        "url": f"/api/personal/media/{uid}/{pid}/{row['slot']}",
                    }
                )
        result["entries"] = entries
        return result


def _verified_mime(path):
    with path.open("rb") as file:
        header = file.read(12)
    if header[4:8] == b"ftyp":
        # The existing MP4 decoder validates local streams and rejects external references.
        probe_video(path)
        return "video/mp4"
    with Image.open(path, formats=list(IMAGE_FORMATS)) as image:
        mime = IMAGE_FORMATS[image.format]
        image.verify()
    # verify() alone does not decode JPEG pixels or subsequent animation frames.
    with Image.open(path, formats=list(IMAGE_FORMATS)) as image:
        pixels = 0
        for index, frame in enumerate(ImageSequence.Iterator(image)):
            area = frame.width * frame.height
            pixels += area
            if area > 34_000_000 or pixels > 150_000_000 or index >= 1000:
                raise ValueError("Image too large")
            frame.load()
    return mime


def _folder(owner, *, create=False):
    folder = ROOT
    for part in (".state", "site-imports", str(owner)):
        folder = folder / part
        if create:
            folder.mkdir(mode=0o700, exist_ok=True)
        if folder.is_symlink():
            abort(404)
    return folder


_SLOT = "owner_id=%s AND uid=%s AND post_id=%s AND slot=%s"


def _download(key):
    with connect() as db:
        row = db.execute(
            "SELECT object_id,mime,size_bytes FROM site_import_media WHERE " + _SLOT + " FOR SHARE", key
        ).fetchone()
        if not row or not row["object_id"]:
            abort(404)
        path = _folder(key[0]) / row["object_id"]
        # Open before the row lock is released. A concurrent replacement may
        # then retire the old name without interrupting this reader's stream.
        if path.is_symlink() or not path.is_file() or path.stat().st_size != row["size_bytes"]:
            abort(404)
        response = send_file(path, mimetype=row["mime"], conditional=True, etag=False)
        response.headers.update(
            {
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
                "Cross-Origin-Resource-Policy": "same-origin",
                "Content-Security-Policy": "default-src 'none'; sandbox",
                "Accept-Ranges": "bytes",
            }
        )
        return response


def _chunk():
    if request.mimetype != "application/octet-stream":
        abort(415)
    params = _query(("offset", "total", "upload", "part"))
    if not all(re.fullmatch("0|[1-9][0-9]{0,15}", params.get(k, "")) for k in ("offset", "total")):
        abort(400)
    offset, total = int(params["offset"]), int(params["total"])
    if total > MAX_FILE or (request.content_length or 0) > MAX_CHUNK:
        abort(413)
    body = request.stream.read(MAX_CHUNK + 1)
    if len(body) > MAX_CHUNK:
        abort(413)
    if not body or offset + len(body) > total:
        abort(400)
    upload = part_hash = None
    if "upload" in params or "part" in params:
        upload, part_hash = _digest(params.get("upload")), _digest(params.get("part"))
        if (offset % MAX_CHUNK or len(body) != min(total-offset, MAX_CHUNK)
                or hashlib.sha256(body).hexdigest() != part_hash):
            abort(400)
    return offset, total, body, upload, part_hash


def _reserve(db, key, offset, total, upload=None):
    if offset and not upload:
        row = db.execute("SELECT * FROM site_import_media WHERE " + _SLOT + " FOR UPDATE", key).fetchone()
        if not row or row["pending_hash"] or row["pending_size"] != offset or row["pending_total"] != total:
            abort(409)
        return row
    row = db.execute(
        "SELECT lock_import_slot(%s,%s,%s,%s::smallint,%s,%s,%s) AS receipt", (*key, upload, total, MAX_USER_BYTES)
    ).fetchone()["receipt"]
    if "error" in row:
        abort(row["error"])
    capacity = row.get("capacity", total)
    if row["object_id"] and not _present(_folder(key[0]) / row["object_id"], row["size_bytes"]):
        db.execute("""UPDATE site_import_media SET object_id=NULL,upload_hash=NULL,zip_crc32=NULL,
                   size_bytes=0,mime=NULL WHERE """ + _SLOT, key)
        capacity += row["size_bytes"]
        row["object_id"] = row["upload_hash"] = None
    if upload and row["upload_hash"] == upload:
        if row["size_bytes"] != total:
            abort(409)
    elif total > capacity:
        abort(413)
    return row


def _clear_pending(db, key, old, part):
    part.unlink(missing_ok=True)
    if old:
        db.execute("""UPDATE site_import_media SET pending_size=0,pending_total=0,pending_hash=NULL,
                   received='{}',pending_at=NULL WHERE """ + _SLOT, key)
    else:
        db.execute("DELETE FROM site_import_media WHERE " + _SLOT, key)


def _zip_crc32(path):
    checksum = 0
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            checksum = zlib.crc32(block, checksum)
    return f"{checksum:08x}"


def expire_uploads(db):
    rows = db.execute("""SELECT owner_id,uid,post_id,slot,object_id FROM site_import_media
                         WHERE pending_at < now()-interval '7 days'
                         ORDER BY pending_at LIMIT 50 FOR UPDATE SKIP LOCKED""").fetchall()
    for row in rows:
        key = tuple(row[k] for k in ("owner_id", "uid", "post_id", "slot"))
        owner, uid, pid, slot = key
        try:
            _clear_pending(db, key, row["object_id"], _folder(owner) / f"{uid}-{pid}-{slot}.part")
        except (OSError, NotFound):
            # A temporarily unavailable owner directory must not block other accounts.
            continue


@imports.route("/media/<uid>/<pid>/<slot>", methods=["GET", "POST"])
def media(uid, pid, slot):
    if slot not in ("0", "1", "2", "3"):
        abort(400)
    key = g.site_user["id"], _identifier(uid), _identifier(pid), int(slot)
    if request.method != "POST":
        return _download(key)
    offset, total, body, upload, part_hash = _chunk()
    folder = _folder(key[0], create=True)
    part = folder / f"{uid}-{pid}-{slot}.part"
    with connect() as db:
        hashes = {}
        row = _reserve(db, key, offset, total, upload)
        if upload:
            if row["upload_hash"] == upload:
                return {"complete": True}
            if row["pending_hash"] != upload or row["pending_total"] != total or not _present(part, total):
                if part.is_symlink():
                    abort(409)
                part.unlink(missing_ok=True)
                with os.fdopen(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
                    file.truncate(total)
                row.update(received={}, pending_size=0)
            hashes = row["received"]
            index = str(offset // MAX_CHUNK)
            if index in hashes:
                if hashes[index] != part_hash:
                    abort(409)
                return {"complete": False}
            hashes[index] = part_hash
        old = row["object_id"]
        if part.is_symlink() or (offset and not part.is_file()):
            abort(409)
        with os.fdopen(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600), "wb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                abort(409)
            if upload:
                if info.st_size != total:
                    abort(409)
            else:
                if offset and info.st_size != offset:
                    abort(409)
                file.truncate(offset)
            file.seek(offset)
            file.write(body)
        received = (row["pending_size"] if upload else offset) + len(body)
        if received < total:
            db.execute(
                """UPDATE site_import_media SET pending_size=%s,pending_total=%s,pending_hash=%s,
                   received=%s,pending_at=now() WHERE """ + _SLOT,
                (received, total, upload, Jsonb(hashes), *key),
            )
            return {"complete": False}
        try:
            if upload:
                manifest = "".join(hashes[str(i)] for i in range(len(hashes))).encode("ascii")
                if hashlib.sha256(manifest).hexdigest() != upload:
                    raise ValueError("Chunk manifest mismatch")
            mime = _verified_mime(part)
        except (ValueError, OSError, SyntaxError, EOFError, struct.error, Image.DecompressionBombError):
            _clear_pending(db, key, old, part)
            return {"error": "文件损坏或媒体格式不受支持。"}, 400
        token = secrets.token_hex(16)
        db.execute(
            """UPDATE site_import_media SET object_id=%s,mime=%s,size_bytes=%s,upload_hash=%s,zip_crc32=%s,
               pending_size=0,pending_total=0,pending_hash=NULL,received='{}',pending_at=NULL WHERE """
            + _SLOT,
            (token, mime, total, upload, _zip_crc32(part) if upload else None, *key),
        )
        part.replace(folder / token)
    if old:
        (folder / old).unlink(missing_ok=True)
    return {"complete": True}
