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


def recover_exclusions():
    root = journal_dir()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with connect() as db:
        apply_journal(db, root)
