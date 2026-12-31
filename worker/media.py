"""Private object storage and verified media publication."""

import contextlib
import hashlib
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import tempfile
import time
import uuid
from contextvars import ContextVar
from email.utils import parsedate_to_datetime
from functools import partial
from itertools import chain
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import boto3
import urllib3
from botocore.exceptions import BotoCoreError, ClientError
from PIL import Image
from psycopg import Pipeline

from .database import ROOT
from .ingest import LOCK, guard, queue, retire_unused
from .video import capture_hls, probe_video
from .video_recovery import VideoValidationError, video_scope

CHUNK = 256 * 1024
MEDIA_HOSTS = {"pbs.twimg.com", "video.twimg.com", "abs.twimg.com"}
_connections = ContextVar("archive_media_connections", default=None)


# The scheduler persists exception class names, never these diagnostic messages.
class MediaLimitError(ValueError):
    pass


class MediaFormatError(ValueError):
    pass


class MediaChecksumError(ValueError):
    pass


@contextlib.contextmanager
def media_connections():
    """One bounded set of persistent clients per queue lane, drained on exit."""
    clients = {}
    token = _connections.set(clients)
    try:
        yield
    finally:
        _connections.reset(token)
        for _, client in clients.values():
            client.close()


def _cdn_pool(host, addresses):
    clients = _connections.get()
    if clients is not None and host in clients:
        address, pool = clients[host]
        if address in addresses:
            return contextlib.nullcontext(pool)
        clients.pop(host)
        pool.close()
    pool = urllib3.HTTPSConnectionPool(
        addresses[0],
        port=443,
        server_hostname=host,
        assert_hostname=host,
        timeout=urllib3.Timeout(connect=10, read=30),
    )
    if clients is None:
        return contextlib.closing(pool)
    clients[host] = (addresses[0], pool)
    return contextlib.nullcontext(pool)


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
def media_response(url, byte_range=None, *, expected_scope=None):
    """Only this transport may resolve URLs or follow media redirects."""
    headers = {"Accept-Encoding": "identity"}
    if byte_range:
        start, length = byte_range
        headers["Range"] = f"bytes={start}-{start + length - 1}"
    for _ in range(4):
        parts = validated_url(url)
        if expected_scope is not None and video_scope(url) != expected_scope:
            raise VideoValidationError("video_hls_scope", "Unexpected HLS media location")
        addresses = [
            item[4][0] for item in socket.getaddrinfo(parts.hostname, 443, type=socket.SOCK_STREAM)
        ]
        if not addresses or not all(ipaddress.ip_address(ip).is_global for ip in addresses):
            raise ValueError("Media address must be public")
        # Validate DNS on every request and redirect, including HLS segments.
        # A socket can only be reused while its pinned IP is still advertised.
        with _cdn_pool(parts.hostname, addresses) as pool:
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
    raise ValueError("Too many media redirects")


def max_media_bytes(kind=None):
    """Use the video ceiling for backup preflight until the slot kind is known."""
    default = (512 if kind == "image" else 1024) * 1024 ** 2
    return int(os.getenv("ARCHIVE_MAX_MEDIA_BYTES", default))


def download(url, path, *, expected_scope=None):
    limit = max_media_bytes("video" if urlsplit(url).hostname == "video.twimg.com" else "image")
    direct_limit = min(limit, int(os.getenv("ARCHIVE_MAX_SPOOL_BYTES", str(2 * limit))))
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".capture-") as temp:
        root = Path(temp)
        output = root / "media"
        fetch = partial(media_response, expected_scope=expected_scope) if expected_scope else media_response
        with fetch(url) as (final_url, chunks):
            chunks = iter(chunks)
            first = next(chunks, b"")
            chunks = chain((first,), chunks)
            if expected_scope or first.startswith(b"#EXTM3U") or urlsplit(final_url).path.lower().endswith(".m3u8"):
                capture_hls(final_url, chunks, output, limit, fetch, validated_url)
            else:
                with output.open("xb") as stream:
                    for part in chunks:
                        if stream.tell() + len(part) > direct_limit:
                            raise MediaLimitError("Attachment exceeds configured limit")
                        stream.write(part)
        os.replace(output, path)


def _inspect(path, kind):
    size = path.stat().st_size
    if size <= 0:
        raise MediaFormatError("Invalid attachment size")
    if size > max_media_bytes(kind):
        raise MediaLimitError("Invalid attachment size")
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
                raise MediaFormatError("Unsupported image format")
            metadata = (im.width, im.height, None, None)
            im.verify()
    elif kind in ("video", "animated_gif"):
        metadata = probe_video(path)
        mime = "video/mp4"
    else:
        raise MediaFormatError("Unsupported playback format")
    with path.open("rb") as f:
        sha = hashlib.file_digest(f, "sha256").hexdigest()
    return sha, size, mime, metadata


def inspect_file(path, kind):
    return _inspect(path, kind)[:3]


def local_path(key):
    if not re.fullmatch(r"objects/[a-f0-9]{2}/[a-f0-9]{64}/[a-f0-9]{32}", key):
        raise ValueError("Invalid storage key")
    return Path(os.getenv("ARCHIVE_MEDIA_ROOT", ROOT / ".state" / "media")) / key


def bucket_client(*, single_attempt=False):
    from botocore.config import Config

    # Reservations for assembling offline packages cover exactly one attempt.
    clients = None if single_attempt else _connections.get()
    if clients is not None and "r2" in clients:
        return clients["r2"][1]
    account = os.environ["R2_ACCOUNT_ID"]
    if not re.fullmatch("[a-fA-F0-9]{32}", account):
        raise ValueError("Invalid R2 account ID")
    client = boto3.client(
        "s3",
        endpoint_url=f"https://{account}.r2.cloudflarestorage.com",
        region_name="auto",
        aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
        config=Config(
            request_checksum_calculation="when_required", response_checksum_validation="when_required",
            **({"retries": {"total_max_attempts": 1}} if single_attempt else {}),
        ),
    )
    if clients is not None:
        clients["r2"] = (None, client)
    return client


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
        raise MediaChecksumError("Stored object failed checksum")


def variant_info(db, vid):
    return db.execute(
        """SELECT v.*,s.media_kind,coalesce(p.author_user_id,us.user_id) author_user_id,p.post_id FROM media_variants v JOIN media_slots s USING(slot_id)
                          LEFT JOIN post_versions pv ON pv.version_id=s.post_version_id LEFT JOIN posts p ON p.post_id=pv.post_id
                          LEFT JOIN user_snapshots us ON us.snapshot_id=s.user_snapshot_id WHERE v.variant_id=%s
                          AND NOT EXISTS(SELECT 1 FROM exclusions WHERE post_id=p.post_id)""",
        (vid,),
    ).fetchone()


def _attachment_read(db, vid, sha):
    # Read selection rules and the previous digest in one snapshot under
    # the publication guard. Rules on posts never apply to profile images.
    return db.execute(
        """SELECT v.object_sha256,EXISTS (
                 SELECT FROM media_rules m WHERE m.user_id=p.author_user_id AND m.sha256=%s
           ) AS blocked
           FROM media_variants v JOIN media_slots s USING(slot_id)
           LEFT JOIN post_versions pv ON pv.version_id=s.post_version_id
           LEFT JOIN posts p ON p.post_id=pv.post_id
           WHERE v.variant_id=%s AND NOT EXISTS (SELECT FROM exclusions WHERE post_id=p.post_id)""",
        (sha, vid),
    )


def attach(db, vid, sha, restore_verified=False):
    return _attach(db, vid, sha, restore_verified, _attachment_read(db, vid, sha).fetchone())


def _attach(db, vid, sha, restore_verified, data):
    if not data:
        return False
    blocked = not restore_verified and data["blocked"]
    if blocked:
        db.execute(
            """UPDATE media_variants SET state='not_selected',required_for_slot=false,
               object_sha256=NULL,verified_at=NULL WHERE variant_id=%s""",
            (vid,),
        )
    else:
        db.execute(
            """UPDATE media_variants SET state='verified',object_sha256=%s,
               verified_at=now(),last_error_code=NULL WHERE variant_id=%s""",
            (sha, vid),
        )
    previous = data["object_sha256"]
    if previous and (blocked or previous != sha):
        retire_unused(db, {previous})
    return not blocked


def _publication_state(db, vid, sha, *, exclude=None, validate_lease=None):
    # The caller holds the variant and digest locks (or the archive writer
    # lock). Queue the two read-only lookups with the lease/URL check. No
    # metadata may be changed until that check has succeeded.
    replicas = db.execute(
        """SELECT * FROM object_replicas WHERE object_sha256=%s AND state='verified'
           AND NOT retired AND replica_id IS DISTINCT FROM %s LIMIT 1""",
        (sha, exclude),
    )
    attachment = _attachment_read(db, vid, sha)
    if validate_lease:
        validate_lease(db)
    return replicas.fetchone(), attachment.fetchone()


def plan_upload(db, vid, sha, size, mime, restore_verified=False):
    guard(db)
    state = _publication_state(db, vid, sha)
    replica, fresh, _ = _plan_upload(db, vid, sha, size, mime, restore_verified, state)
    return replica, fresh


def _plan_upload(db, vid, sha, size, mime, restore_verified, state):
    existing, data = state
    if not data:
        return None, False, None
    if existing:
        return (existing if _attach(db, vid, sha, restore_verified, data) else None), False, None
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
                      VALUES (%s,%s,%s,%s) RETURNING *, (SELECT identity FROM archive_identity) AS intent_identity""",
        (sha, backend, storage, key),
    ).fetchone()
    # Resolve the local crash journal's namespace with the reservation.
    # It never goes to the transport, and never outlives this transaction.
    identity = row.pop("intent_identity")
    return row, True, identity


def finish_upload(db, vid, r, restore_verified=False):
    guard(db)
    state = _publication_state(db, vid, r["object_sha256"], exclude=r["replica_id"])
    return _finish_upload(db, vid, r, restore_verified, state)


def _finish_upload(db, vid, r, restore_verified, state):
    other, data = state
    keep = _attach(db, vid, r["object_sha256"], restore_verified, data)
    # put() has already read the bytes back and verified their digest. Even
    # a losing upload consumes storage until GC removes that exact key.
    retire = other is not None or not keep
    db.execute(
        """UPDATE object_replicas SET state='verified',retired=%s,verification_method=%s,
                  stored_at=now(),verified_at=now()
                  WHERE replica_id=%s""",
        (retire, "local_sha256" if r["backend"] == "local" else "sha256_readback", r["replica_id"]),
    )
    if retire:
        queue(db, "gc", str(r["replica_id"]), {"replica": r["replica_id"]}, priority=15)
        return other["replica_id"] if other and keep else None
    return r["replica_id"]


def intent_dir(db, identity=None):
    if identity is None:
        identity = db.execute("SELECT identity FROM archive_identity").fetchone()["identity"]
    return Path(os.getenv("ARCHIVE_INTENT_DIR", ROOT / ".state" / "transfers")) / str(identity)


def record_intent(db, r, *, identity=None):
    root = intent_dir(db, identity)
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
    return root / name


def publish_file(
    db, vid, path, *, durable=False, validate_lease=None, complete_job=None, restore_verified=False
):
    data = variant_info(db, vid)
    if not data:
        if complete_job:
            guard(db)
            complete_job(db)
        return None
    inspection = _inspect(path, data["media_kind"])

    def upload(replica):
        put(replica, path, inspection[2])

    return publish_inspected(
        db, vid, inspection, upload, durable=durable, validate_lease=validate_lease,
        complete_job=complete_job, restore_verified=restore_verified,
    )


def _publication_guard(db, vid, sha):
    # Other writers (deletion, exclusions, recovery, backups) still take the
    # exclusive archive guard. Concurrent publishers can only race on the
    # same variant or on a digest they attach/retire. Lock both old and new
    # hashes in a stable order, in a fresh snapshot after the variant lock.
    db.execute("SELECT pg_advisory_xact_lock_shared(%s)", (LOCK,))
    db.execute("SELECT pg_advisory_xact_lock(735399404,hashtext(%s))", (str(vid),))
    db.execute(
        """SELECT pg_advisory_xact_lock(735399405, key) FROM (
              SELECT hashtext(%s) AS key
              UNION SELECT hashtext(object_sha256) FROM media_variants
                    WHERE variant_id=%s AND object_sha256 IS NOT NULL
              ORDER BY key
           ) digests""", (sha, vid),
    )


def publish_inspected(
    db, vid, inspection, upload, *, durable, validate_lease, complete_job, restore_verified=False
):
    """One reservation, deduplication and recovery protocol for both transports."""
    sha, size, mime, metadata = inspection

    def lock_and_validate(*, exclude=None):
        if durable and validate_lease and not restore_verified:
            _publication_guard(db, vid, sha)
        else:
            guard(db)
        return _publication_state(db, vid, sha, exclude=exclude, validate_lease=validate_lease)

    # Group adjacent writes on a remote database. Keep the two transaction
    # boundaries around the external PUT, with a fresh lease check on each side.
    with db.pipeline() if Pipeline.is_supported() else contextlib.nullcontext():
        state = lock_and_validate()
        width, height, duration, codec = metadata
        db.execute(
            """UPDATE media_variants SET width=%s,height=%s,duration_seconds=%s,video_codec=%s,
               source_content_type=%s WHERE variant_id=%s""",
            (width, height, duration, codec, mime, vid),
        )
        r, fresh, identity = _plan_upload(db, vid, sha, size, mime, restore_verified, state)
        if not fresh:
            if complete_job:
                complete_job(db)
            return r["replica_id"] if r else None
        intent = record_intent(db, r, identity=identity)
        if durable:
            db.execute("SELECT pg_advisory_lock(735399402,hashtext(%s))", (r["location_key"],))
    if durable:
        db.commit()
    try:
        etag = upload(r)
        with db.pipeline() if Pipeline.is_supported() else contextlib.nullcontext():
            # Re-read after the external PUT, even for a matching digest.
            state = lock_and_validate(exclude=r["replica_id"])
            if etag:
                db.execute("UPDATE object_replicas SET provider_etag=%s WHERE replica_id=%s",
                           (etag, r["replica_id"]))
            result = _finish_upload(db, vid, r, restore_verified, state)
            if complete_job:
                complete_job(db)
        if durable:
            db.commit()
            # Acknowledged, verified winners need no sweep under the archive
            # lock. Uncertain commits and retired generations still do.
            if result == r["replica_id"]:
                with contextlib.suppress(OSError):
                    intent.unlink(missing_ok=True)
        return result
    finally:
        if durable:
            db.rollback()
            db.execute("SELECT pg_advisory_unlock(735399402,hashtext(%s))", (r["location_key"],))
            db.commit()


def _managed_location(r):
    # Keys are generations, not just digests. Never delete another bucket's
    # files or treat an unsupported backend as a path on this machine.
    key = r["location_key"]
    match = re.fullmatch(r"objects/([a-f0-9]{2})/([a-f0-9]{64})/([a-f0-9]{32})", key)
    if not match or match[1] != match[2][:2] or r.get("object_sha256", match[2]) != match[2]:
        raise ValueError("Unexpected object generation")
    if r["backend"] == "r2":
        if os.getenv("ARCHIVE_STORAGE") != "r2" or r["storage_name"] != os.environ.get("R2_BUCKET"):
            raise ValueError("Unmanaged bucket")
    elif r["backend"] == "local" and r["storage_name"] == "local":
        dest = local_path(key)
        root = Path(os.getenv("ARCHIVE_MEDIA_ROOT", ROOT / ".state" / "media"))
        if dest.resolve() != root.resolve() / key:
            raise ValueError("Unexpected local media path")
    else:
        raise ValueError("Unmanaged storage")
    return match[3]


def collect_replica(db, rid):
    guard(db)
    r = db.execute(
        "SELECT * FROM object_replicas WHERE replica_id=%s AND retired FOR UPDATE", (rid,)
    ).fetchone()
    if not r:
        return
    generation = _managed_location(r)
    if not db.execute(
        "SELECT pg_try_advisory_xact_lock(735399402,hashtext(%s)) AS ok", (r["location_key"],)
    ).fetchone()["ok"]:
        raise OSError("Transfer still in progress")
    sha = r["object_sha256"]
    # Recheck just before the physical delete, not only at preview time. New
    # links may have been made while the job was waiting. A concurrent upload
    # of identical bytes can also leave one redundant retired generation.
    db.execute("SELECT 1 FROM objects WHERE sha256=%s FOR UPDATE", (sha,))
    unsafe = db.execute(
        """SELECT 1 WHERE EXISTS(SELECT FROM object_references WHERE sha256=%s)
           AND NOT EXISTS(SELECT FROM object_replicas WHERE object_sha256=%s
               AND replica_id<>%s AND state='verified' AND NOT retired)""",
        (sha, sha, rid),
    ).fetchone()
    if unsafe:
        raise ValueError("Refusing to remove last referenced replica")
    delete_object(r)
    db.execute("DELETE FROM object_replicas WHERE replica_id=%s", (rid,))
    # A verified transfer already finished. A pending PUT may still arrive
    # after the DELETE, so retain its intent for a delayed reconciliation.
    if r["state"] == "verified":
        with contextlib.suppress(OSError):
            (intent_dir(db) / generation).unlink(missing_ok=True)


def delete_object(r):
    _managed_location(r)
    if r["backend"] == "r2":
        bucket_client().delete_object(Bucket=r["storage_name"], Key=r["location_key"])
    else:
        local_path(r["location_key"]).unlink(missing_ok=True)


def _repair_gc(db):
    # Maintenance already owns the archive guard. Do not scan all references
    # on every poll or perform R2 LIST requests on the normal worker path.
    if not db.execute(
        """UPDATE object_gc_schedule SET next_scan=clock_timestamp()+interval '1 hour'
           WHERE next_scan<=clock_timestamp() RETURNING singleton"""
    ).fetchone():
        return
    backend = os.getenv("ARCHIVE_STORAGE", "local")
    if backend not in ("local", "r2"):
        return
    store = os.getenv("R2_BUCKET") if backend == "r2" else "local"
    candidates = db.execute(
        """SELECT r.replica_id,r.object_sha256,r.retired
           FROM object_replicas r
           LEFT JOIN jobs j ON j.job_type='gc' AND j.dedupe_key=r.replica_id::text
           WHERE r.backend=%s AND r.storage_name=%s
           AND r.location_key='objects/'||left(r.object_sha256,2)||'/'||r.object_sha256||'/'||right(r.location_key,32)
           AND right(r.location_key,32) ~ '^[0-9a-f]{32}$'
           AND ((NOT r.retired AND r.state='verified'
                 AND NOT EXISTS (SELECT FROM object_references v WHERE v.sha256=r.object_sha256))
             OR (r.retired AND (j.job_id IS NULL OR j.state IN ('succeeded','dead_letter')
                 OR (j.state='paused' AND j.last_error_code IS DISTINCT FROM 'manual_pause')
                 OR (j.state='ready' AND j.attempts>=j.max_attempts))
                 AND (NOT EXISTS (SELECT FROM object_references v WHERE v.sha256=r.object_sha256)
                      OR EXISTS (SELECT FROM object_replicas c WHERE c.object_sha256=r.object_sha256
                                  AND c.state='verified' AND NOT c.retired))))
           ORDER BY r.replica_id LIMIT 200""",
        (backend, store),
    ).fetchall()
    if not candidates:
        return
    ids = [r["replica_id"] for r in candidates]
    db.execute("""UPDATE object_replicas SET retired=true WHERE replica_id=ANY(%s)""", (ids,))
    db.execute(
        """INSERT INTO jobs(job_type,dedupe_key,payload,priority)
           SELECT 'gc',id::text,jsonb_build_object('replica',id),15 FROM unnest(%s::bigint[]) id
           ON CONFLICT(job_type,dedupe_key) DO UPDATE SET
             state='ready',payload=excluded.payload,priority=excluded.priority,
             attempts=0,updated_at=now(),run_after=greatest(jobs.run_after,now())
           WHERE (jobs.state NOT IN ('leased','ready') AND
                  (jobs.state<>'paused' OR jobs.last_error_code IS DISTINCT FROM 'manual_pause')) OR
                 (jobs.state='ready' AND jobs.attempts>=jobs.max_attempts)""",
        (ids,),
    )
    if len(ids) == 200:
        db.execute("UPDATE object_gc_schedule SET next_scan=now()+interval '1 minute'")


def _reap_intent(db, path):
    if path.is_symlink() or path.stat().st_mtime > time.time():
        return
    entry = json.loads(path.read_text())
    if not isinstance(entry, dict) or _managed_location(entry) != path.stem:
        raise ValueError("Mismatched transfer intent")
    key = entry["location_key"]
    if not db.execute(
        "SELECT pg_try_advisory_xact_lock(735399402,hashtext(%s)) AS ok", (key,)
    ).fetchone()["ok"]:
        return
    state = db.execute(
        """SELECT state,retired FROM object_replicas
           WHERE backend=%s AND storage_name=%s AND location_key=%s""",
        (entry["backend"], entry["storage_name"], key),
    ).fetchone()
    if state:
        if state["state"] == "verified" and not state["retired"]:
            path.unlink(missing_ok=True)
        return
    # Only an archive-specific write intent proves ownership of a rolled-back
    # PUT. Never delete based on a bucket listing alone.
    delete_object(entry)
    if entry["backend"] == "r2" and path.suffix != ".recheck":
        deadline = time.time() + 86400
        os.utime(path, (deadline, deadline))
        path.rename(path.with_suffix(".recheck"))
    else:
        path.unlink(missing_ok=True)


def reap_uploads(db):
    guard(db)
    _repair_gc(db)
    root = intent_dir(db)
    # The exclusive guard prevents new reservations while we sweep. Check
    # in-flight generations in one round trip rather than twice per upload.
    pending = db.execute(
        """SELECT replica_id,backend,storage_name,location_key,object_sha256,
                  pg_try_advisory_xact_lock(735399402,hashtext(location_key)) AS available
           FROM object_replicas WHERE state='pending' AND NOT retired AND backend=%s""",
        (os.getenv("ARCHIVE_STORAGE", "local"),),
    ).fetchall()
    active = {r["location_key"].rsplit("/", 1)[-1] for r in pending if not r["available"]}
    for path in root.glob("*"):
        if path.stem in active or not re.fullmatch(r"[0-9a-f]{32}(?:\.recheck)?", path.name):
            continue
        try:
            _reap_intent(db, path)
        except (OSError, ValueError, TypeError, KeyError, BotoCoreError, ClientError) as exc:
            if isinstance(exc, FileNotFoundError) and not path.exists():
                continue  # The transfer finished after we listed the directory.
            # Do not kill the capture and export workers on a single broken
            # intent or temporary bucket error. Keep it for a later retry.
            logging.getLogger(__name__).warning(
                "Transfer cleanup deferred (%s)", type(exc).__name__
            )
            with contextlib.suppress(OSError):
                retry = time.time() + 900
                os.utime(path, (retry, retry), follow_symlinks=False)
    for row in pending:
        try:
            _managed_location(row)
        except (ValueError, OSError):
            continue
        if row["available"]:
            db.execute(
                "UPDATE object_replicas SET retired=true WHERE replica_id=%s", (row["replica_id"],)
            )
            queue(db, "gc", str(row["replica_id"]), {"replica": row["replica_id"]}, priority=15)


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
