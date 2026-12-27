"""Durable per-ID decisions stored independently of the content database."""

import json
import os
import re
import tempfile
import time
from itertools import islice
from pathlib import Path

from psycopg.types.json import Jsonb

from .database import ROOT, connect
from .ingest import exclude_many, guard, identifier, timestamp


def journal_dir():
    return Path(os.getenv("ARCHIVE_JOURNAL_DIR", ROOT / ".state" / "exclusions"))


def write_marker(name, contents):
    root = journal_dir()
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    path = root / name
    if path.is_file() and path.read_bytes() == contents:
        return
    with tempfile.NamedTemporaryFile(dir=root, prefix=".decision-", delete=False) as temp:
        try:
            temp.write(contents)
            temp.flush()
            os.fsync(temp.fileno())
            os.replace(temp.name, root / name)
        finally:
            Path(temp.name).unlink(missing_ok=True)
    fd = os.open(root, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def validate_fingerprints(data):
    # The portable backup and external journal are both untrusted. Reject
    # unknown fields so a decision cannot turn into a second content archive.
    if not isinstance(data, dict) or set(data) != {
        "authorId",
        "createdAt",
        "versions",
        "media",
        "sources",
    }:
        raise ValueError("Invalid deletion fingerprints")
    if data["authorId"] is not None:
        identifier(data["authorId"])
    timestamp(data["createdAt"])
    for key in ("versions", "media", "sources"):
        if not isinstance(data[key], list) or any(
            not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha) for sha in data[key]
        ):
            raise ValueError("Invalid deletion fingerprint digest")


def save_fingerprints(db, records):
    for pid, data in records.items():
        identifier(pid)
        validate_fingerprints(data)
    if records:
        db.execute(
            """UPDATE exclusions x SET fingerprints=f.value FROM jsonb_each(%s) f
               WHERE x.post_id=f.key AND x.fingerprints IS NULL""",
            (Jsonb(records),),
        )


def remember(pid, fingerprints=None):
    data = b""
    if fingerprints is not None:
        validate_fingerprints(fingerprints)
        data = json.dumps({"fingerprints": fingerprints}, sort_keys=True).encode()
    write_marker(identifier(pid), data)


def remember_rule(uid, sha):
    if not re.fullmatch(r"[0-9a-f]{64}", sha):
        raise ValueError("Invalid media hash")
    write_marker("image-" + identifier(uid) + "-" + sha, b"")


def allow_future(db, pid):
    guard(db)
    pid = identifier(pid)
    if not db.execute("SELECT 1 FROM exclusions WHERE post_id=%s", (pid,)).fetchone():
        return False
    write_marker(pid, json.dumps({"allowAfterNs": time.time_ns()}).encode())
    db.execute("DELETE FROM exclusions WHERE post_id=%s", (pid,))
    return True


def apply_exclusions(db, decisions):
    """Replay the journal and portable backups in bounded database batches."""
    entries = iter(decisions)
    while batch := dict(islice(entries, 500)):
        ids = [identifier(pid) for pid in batch]
        existing = {
            row["post_id"]: row["recorded"]
            for row in db.execute(
                """SELECT post_id, fingerprints IS NOT NULL recorded
                   FROM exclusions WHERE post_id=ANY(%s)""",
                (ids,),
            )
        }
        exclude_many(db, batch.keys() - existing.keys())
        save_fingerprints(
            db, {pid: data for pid, data in batch.items() if data is not None and not existing.get(pid)}
        )


def apply_journal(db, folder):
    guard(db)
    allowed = {}
    deleted = {}
    for entry in folder.iterdir():
        if not entry.is_file():
            continue
        if match := re.fullmatch(r"image-([0-9]{1,32})-([0-9a-f]{64})", entry.name):
            db.execute("INSERT INTO users(user_id) VALUES (%s) ON CONFLICT DO NOTHING", (match[1],))
            db.execute("INSERT INTO media_rules VALUES (%s,%s) ON CONFLICT DO NOTHING", match.groups())
        elif re.fullmatch(r"[0-9]{1,32}", entry.name):
            raw = entry.read_bytes()
            decision = json.loads(raw) if raw else {}
            if not isinstance(decision, dict):
                raise ValueError("Invalid deletion journal entry")
            if set(decision) == {"allowAfterNs"}:
                cutoff = decision["allowAfterNs"]
                if type(cutoff) is not int or cutoff <= 0:
                    raise ValueError("Invalid deletion journal entry")
                allowed[entry.name] = cutoff
                db.execute("DELETE FROM exclusions WHERE post_id=%s", (entry.name,))
            elif not raw or set(decision) == {"fingerprints"}:
                deleted[entry.name] = decision.get("fingerprints")
            else:
                raise ValueError("Invalid deletion journal entry")
    apply_exclusions(db, deleted.items())
    return allowed


def restore_decisions(db, supplied):
    local = journal_dir()
    local.mkdir(parents=True, mode=0o700, exist_ok=True)
    released = apply_journal(db, local)
    if local.resolve() != supplied.resolve():
        # The caller explicitly supplies their latest independent journal.
        for marker in supplied.iterdir():
            if marker.is_file() and re.fullmatch(r"[0-9]{1,32}", marker.name):
                released.pop(marker.name, None)
        released.update(apply_journal(db, supplied))
    return released


def retain_restored_decisions(db, supplied):
    if journal_dir().resolve() != supplied.resolve():
        for marker in supplied.iterdir():
            if marker.is_file() and re.fullmatch(
                r"(?:[0-9]{1,32}|image-[0-9]{1,32}-[0-9a-f]{64})", marker.name
            ):
                write_marker(marker.name, marker.read_bytes())
    for row in db.execute("SELECT post_id,fingerprints FROM exclusions"):
        remember(row["post_id"], row["fingerprints"])
    for row in db.execute("SELECT user_id,sha256 FROM media_rules"):
        remember_rule(row["user_id"], row["sha256"])


def recover_exclusions():
    root = journal_dir()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with connect() as db:
        apply_journal(db, root)
