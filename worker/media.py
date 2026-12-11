"""Private object storage and verified media publication."""

import contextlib
import hashlib
import ipaddress
import json
import os
import re
import shutil
import socket
import tempfile
import time
import uuid
from email.utils import parsedate_to_datetime
from itertools import chain
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import boto3
import urllib3
from PIL import Image

from .database import ROOT
from .ingest import guard, queue
from .video import capture_hls, probe_video

CHUNK = 256 * 1024
MEDIA_HOSTS = {"pbs.twimg.com", "video.twimg.com", "abs.twimg.com"}


def validated_url(url):
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.hostname not in MEDIA_HOSTS
        or parts.port not in (None, 443)
        or parts.username is not None
        or parts.password is not None
        or parts.fragment
    ):
        raise ValueError("Unsupported media address")
    return parts


class UpstreamError(Exception):
    def __init__(self, status, retry_after=0):
        self.status = status
        self.retry_after = retry_after
        super().__init__(f"Upstream HTTP {status}")


@contextlib.contextmanager
def media_response(url, byte_range=None):
    """Only this transport may resolve URLs or follow media redirects."""
    headers = {"Accept-Encoding": "identity"}
    if byte_range:
        start, length = byte_range
        headers["Range"] = f"bytes={start}-{start + length - 1}"
    for _ in range(4):
        parts = validated_url(url)
        addresses = [
            item[4][0] for item in socket.getaddrinfo(parts.hostname, 443, type=socket.SOCK_STREAM)
        ]
        if not addresses or not all(ipaddress.ip_address(ip).is_global for ip in addresses):
            raise ValueError("Media address must be public")
        pool = urllib3.HTTPSConnectionPool(
            addresses[0],
            port=443,
            server_hostname=parts.hostname,
            assert_hostname=parts.hostname,
            timeout=urllib3.Timeout(connect=10, read=30),
        )
        try:
            query = parts.path + ("?" + parts.query if parts.query else "")
            with pool.urlopen(
                "GET",
                query,
                headers={**headers, "Host": parts.hostname},
                preload_content=False,
                redirect=False,
                retries=False,
            ) as response:
                if response.status in (301, 302, 303, 307, 308) and response.headers.get("Location"):
                    url = urljoin(url, response.headers["Location"])
                    continue
                if response.status != (206 if byte_range else 200):
                    retry = response.headers.get("Retry-After", "0")
                    try:
                        wait = (
                            int(retry)
                            if retry.isdecimal()
                            else int(parsedate_to_datetime(retry).timestamp() - time.time())
                        )
                    except (ValueError, TypeError, OverflowError):
                        wait = 0
                    raise UpstreamError(response.status, max(0, wait))
                if byte_range and not re.fullmatch(
                    rf"bytes {start}-{start + length - 1}/(?:\d+|\*)",
                    response.headers.get("Content-Range", ""),
                ):
                    raise ValueError("Invalid media byte range")
                yield url, response.stream(CHUNK, decode_content=False)
                return
        finally:
            pool.close()
    raise ValueError("Too many media redirects")


def download(url, path):
    limit = int(os.environ.get("ARCHIVE_MAX_MEDIA_BYTES", "536870912"))
    direct_limit = min(limit, int(os.getenv("ARCHIVE_MAX_SPOOL_BYTES", str(2 * limit))))
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".capture-") as temp:
        root = Path(temp)
        output = root / "media"
        with media_response(url) as (final_url, chunks):
            chunks = iter(chunks)
            first = next(chunks, b"")
            chunks = chain((first,), chunks)
            if first.startswith(b"#EXTM3U") or urlsplit(final_url).path.lower().endswith(".m3u8"):
                capture_hls(final_url, chunks, output, limit, media_response, validated_url)
            else:
                with output.open("xb") as stream:
                    for part in chunks:
                        if stream.tell() + len(part) > direct_limit:
                            raise ValueError("Attachment exceeds configured limit")
                        stream.write(part)
        os.replace(output, path)


def _inspect(path, kind):
    size = path.stat().st_size
    if size <= 0 or size > int(os.getenv("ARCHIVE_MAX_MEDIA_BYTES", "536870912")):
        raise ValueError("Invalid attachment size")
    if kind == "image":
        with Image.open(path) as im:
            mime = {
                "JPEG": "image/jpeg",
                "PNG": "image/png",
                "GIF": "image/gif",
                "WEBP": "image/webp",
                "AVIF": "image/avif",
            }.get(im.format)
            if not mime:
                raise ValueError("Unsupported image format")
            metadata = (im.width, im.height, None, None)
            im.verify()
    elif kind in ("video", "animated_gif"):
        metadata = probe_video(path)
        mime = "video/mp4"
    else:
        raise ValueError("Unsupported playback format")
    with path.open("rb") as f:
        sha = hashlib.file_digest(f, "sha256").hexdigest()
    return sha, size, mime, metadata


def inspect_file(path, kind):
    return _inspect(path, kind)[:3]


def local_path(key):
    if not re.fullmatch(r"objects/[a-f0-9]{2}/[a-f0-9]{64}/[a-f0-9]{32}", key):
        raise ValueError("Invalid storage key")
    return Path(os.getenv("ARCHIVE_MEDIA_ROOT", ROOT / ".state" / "media")) / key


def bucket_client():
    from botocore.config import Config

    account = os.environ["R2_ACCOUNT_ID"]
    if not re.fullmatch("[a-fA-F0-9]{32}", account):
        raise ValueError("Invalid R2 account ID")
    return boto3.client(
        "s3",
        endpoint_url=f"https://{account}.r2.cloudflarestorage.com",
        region_name="auto",
        aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
        config=Config(
            request_checksum_calculation="when_required", response_checksum_validation="when_required"
        ),
    )


def open_object(replica, start=0, end=None):
    key = replica["location_key"]
    if replica["backend"] == "r2":
        args = {"Bucket": replica["storage_name"], "Key": key}
        if start or end is not None:
            args["Range"] = f"bytes={start}-{end if end is not None else ''}"
        return bucket_client().get_object(**args)["Body"]
    f = local_path(key).open("rb")
    f.seek(start)
    return f


def put(replica, path, mime):
    key = replica["location_key"]
    if replica["backend"] == "r2":
        bucket_client().upload_file(
            str(path), replica["storage_name"], key, ExtraArgs={"ContentType": mime}
        )
    else:
        dest = local_path(key)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with path.open("rb") as src, dest.open("xb") as out:
            shutil.copyfileobj(src, out, CHUNK)
            out.flush()
            os.fsync(out.fileno())
    with contextlib.closing(open_object(replica)) as f:
        checksum = hashlib.sha256()
        for chunk in iter(lambda: f.read(CHUNK), b""):
            checksum.update(chunk)
    if checksum.hexdigest() != replica["object_sha256"]:
        raise ValueError("Stored object failed checksum")


def variant_info(db, vid):
    return db.execute(
        """SELECT v.*,s.media_kind,coalesce(p.author_user_id,us.user_id) author_user_id,p.post_id FROM media_variants v JOIN media_slots s USING(slot_id)
                          LEFT JOIN post_versions pv ON pv.version_id=s.post_version_id LEFT JOIN posts p ON p.post_id=pv.post_id
                          LEFT JOIN user_snapshots us ON us.snapshot_id=s.user_snapshot_id WHERE v.variant_id=%s
                          AND NOT EXISTS(SELECT 1 FROM exclusions WHERE post_id=p.post_id)""",
        (vid,),
    ).fetchone()


def attach(db, vid, sha, restore_verified=False):
    data = variant_info(db, vid)
    if not data:
        return False
    if (
        not restore_verified
        and data["post_id"]
        and db.execute(
            "SELECT 1 FROM media_rules WHERE user_id=%s AND sha256=%s", (data["author_user_id"], sha)
        ).fetchone()
    ):
        db.execute(
            "UPDATE media_variants SET state='not_selected',required_for_slot=false WHERE variant_id=%s",
            (vid,),
        )
        return False
    db.execute(
        "UPDATE media_variants SET state='verified',object_sha256=%s,verified_at=now(),last_error_code=NULL WHERE variant_id=%s",
        (sha, vid),
    )
    return True


def plan_upload(db, vid, sha, size, mime, restore_verified=False):
    guard(db)
    if not variant_info(db, vid):
        return None, False
    existing = db.execute(
        "SELECT * FROM object_replicas WHERE object_sha256=%s AND state='verified' AND NOT retired LIMIT 1",
        (sha,),
    ).fetchone()
    if existing:
        attach(db, vid, sha, restore_verified)
        return existing, False
    backend = os.getenv("ARCHIVE_STORAGE", "local")
    if backend not in ("local", "r2"):
        raise ValueError("Unsupported storage backend")
    storage = os.environ["R2_BUCKET"] if backend == "r2" else "local"
    db.execute(
        "INSERT INTO objects(sha256,size_bytes,content_type) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
        (sha, size, mime),
    )
    key = f"objects/{sha[:2]}/{sha}/{uuid.uuid4().hex}"
    row = db.execute(
        """INSERT INTO object_replicas(object_sha256,backend,storage_name,location_key)
                      VALUES (%s,%s,%s,%s) RETURNING *""",
        (sha, backend, storage, key),
    ).fetchone()
    return row, True


def finish_upload(db, vid, r, restore_verified=False):
    guard(db)
    other = db.execute(
        """SELECT replica_id FROM object_replicas WHERE object_sha256=%s AND state='verified'
                        AND NOT retired AND replica_id<>%s LIMIT 1""",
        (r["object_sha256"], r["replica_id"]),
    ).fetchone()
    keep = attach(db, vid, r["object_sha256"], restore_verified)
    if other or not keep:
        db.execute("UPDATE object_replicas SET retired=true WHERE replica_id=%s", (r["replica_id"],))
        queue(db, "gc", str(r["replica_id"]), {"replica": r["replica_id"]})
        return other["replica_id"] if other and keep else None
    db.execute(
        """UPDATE object_replicas SET state='verified',verification_method=%s,stored_at=now(),verified_at=now()
                  WHERE replica_id=%s""",
        ("local_sha256" if r["backend"] == "local" else "sha256_readback", r["replica_id"]),
    )
    return r["replica_id"]


def intent_dir(db):
    identity = db.execute("SELECT identity FROM archive_identity").fetchone()["identity"]
    return Path(os.getenv("ARCHIVE_INTENT_DIR", ROOT / ".state" / "transfers")) / str(identity)


def record_intent(db, r):
    root = intent_dir(db)
    root.mkdir(mode=0o700, exist_ok=True, parents=True)
    name = r["location_key"].split("/")[-1]
    # Stage the record and fsync the directory before the first external write.
    temp = root / (name + ".tmp")
    with temp.open("x") as f:
        json.dump({k: r[k] for k in ("backend", "storage_name", "location_key")}, f)
        f.flush()
        os.fsync(f.fileno())
    temp.rename(root / name)
    fd = os.open(root, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def publish_file(db, vid, path, *, durable=False, validate_lease=None, restore_verified=False):
    data = variant_info(db, vid)
    if not data:
        return None
    sha, size, mime, metadata = _inspect(path, data["media_kind"])
    guard(db)
    if validate_lease:
        validate_lease(db)
    width, height, duration, codec = metadata
    db.execute(
        """UPDATE media_variants SET width=%s,height=%s,duration_seconds=%s,video_codec=%s,
           source_content_type=%s WHERE variant_id=%s""",
        (width, height, duration, codec, mime, vid),
    )
    r, fresh = plan_upload(db, vid, sha, size, mime, restore_verified)
    if not fresh:
        return r["replica_id"] if r else None
    record_intent(db, r)
    if durable:
        db.execute("SELECT pg_advisory_lock(735399402,hashtext(%s))", (r["location_key"],))
        db.commit()
    try:
        put(r, path, mime)
        guard(db)
        if validate_lease:
            validate_lease(db)
        result = finish_upload(db, vid, r, restore_verified)
        if durable:
            db.commit()
        return result
    finally:
        if durable:
            db.rollback()
            db.execute("SELECT pg_advisory_unlock(735399402,hashtext(%s))", (r["location_key"],))
            db.commit()


def collect_replica(db, rid):
    guard(db)
    r = db.execute("SELECT * FROM object_replicas WHERE replica_id=%s AND retired", (rid,)).fetchone()
    if not r:
        return
    delete_object(r)
    db.execute("DELETE FROM object_replicas WHERE replica_id=%s", (rid,))


def delete_object(r):
    if r["backend"] == "r2":
        bucket_client().delete_object(Bucket=r["storage_name"], Key=r["location_key"])
    else:
        local_path(r["location_key"]).unlink(missing_ok=True)


def reap_uploads(db):
    guard(db)
    root = intent_dir(db)
    for path in root.glob("*"):
        if not re.fullmatch("[0-9a-f]{32}", path.name):
            continue
        entry = json.loads(path.read_text())
        key = entry["location_key"]
        if not db.execute(
            "SELECT pg_try_advisory_xact_lock(735399402,hashtext(%s)) AS ok", (key,)
        ).fetchone()["ok"]:
            continue
        state = db.execute(
            "SELECT state,retired FROM object_replicas WHERE location_key=%s", (key,)
        ).fetchone()
        if state and state["state"] == "verified" and not state["retired"]:
            path.unlink(missing_ok=True)
        elif not state:
            # A rolled back transfer may still have committed to object storage.
            # Keep retrying ambiguous R2 keys, including a delayed provider write.
            if entry["backend"] == "r2" and path.stat().st_mtime > time.time():
                continue
            delete_object(entry)
            if entry["backend"] == "r2":
                next_check = time.time() + 86400
                os.utime(path, (next_check, next_check))
            else:
                path.unlink(missing_ok=True)
    pending = db.execute(
        "SELECT replica_id,location_key FROM object_replicas WHERE state='pending' AND NOT retired"
    ).fetchall()
    for row in pending:
        if db.execute(
            "SELECT pg_try_advisory_xact_lock(735399402,hashtext(%s)) AS ok", (row["location_key"],)
        ).fetchone()["ok"]:
            db.execute(
                "UPDATE object_replicas SET retired=true WHERE replica_id=%s", (row["replica_id"],)
            )
            queue(db, "gc", str(row["replica_id"]), {"replica": row["replica_id"]})


def readable(db, vid):
    return db.execute(
        """SELECT r.*,o.content_type,o.size_bytes FROM media_variants v JOIN objects o ON o.sha256=v.object_sha256
                         JOIN object_replicas r ON r.object_sha256=o.sha256 WHERE v.variant_id=%s
                         AND v.state='verified' AND r.state='verified' AND NOT r.retired LIMIT 1""",
        (vid,),
    ).fetchone()


def record_bytes(db, vid):
    with contextlib.closing(open_object(readable(db, vid))) as stream:
        return stream.read()
