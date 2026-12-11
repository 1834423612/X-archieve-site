"""Durable per-ID decisions stored independently of the content database."""

import json
import os
import re
import tempfile
import time
from pathlib import Path

from .database import ROOT, connect
from .ingest import exclude, guard, identifier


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


def remember(pid):
    write_marker(identifier(pid), b"")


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


def apply_journal(db, folder):
    guard(db)
    allowed = {}
    for entry in folder.iterdir():
        if not entry.is_file():
            continue
        if match := re.fullmatch(r"image-([0-9]{1,32})-([0-9a-f]{64})", entry.name):
            db.execute("INSERT INTO users(user_id) VALUES (%s) ON CONFLICT DO NOTHING", (match[1],))
            db.execute("INSERT INTO media_rules VALUES (%s,%s) ON CONFLICT DO NOTHING", match.groups())
        elif re.fullmatch(r"[0-9]{1,32}", entry.name):
            decision = entry.read_bytes()
            if decision:
                cutoff = json.loads(decision)["allowAfterNs"]
                if type(cutoff) is not int or cutoff <= 0:
                    raise ValueError("Invalid deletion journal entry")
                allowed[entry.name] = cutoff
                db.execute("DELETE FROM exclusions WHERE post_id=%s", (entry.name,))
            elif not db.execute("SELECT 1 FROM exclusions WHERE post_id=%s", (entry.name,)).fetchone():
                exclude(db, entry.name)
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
    for row in db.execute("SELECT post_id FROM exclusions"):
        remember(row["post_id"])
    for row in db.execute("SELECT user_id,sha256 FROM media_rules"):
        remember_rule(row["user_id"], row["sha256"])


def recover_exclusions():
    root = journal_dir()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with connect() as db:
        apply_journal(db, root)
