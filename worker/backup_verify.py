"""Independent backup verification and optional native PostgreSQL schema snapshots."""

import hashlib
import json
import os
import re
import subprocess
import tempfile
import zipfile

from psycopg import pq
from psycopg.conninfo import conninfo_to_dict

from .backup import archive_files, export_bundle
from .database import connect
from .ingest import LOCK


def add_database_dump(db, archive, manifest, directory):
    snapshot = db.execute("SELECT pg_export_snapshot() AS id").fetchone()["id"]
    parameters = dict(db.info.get_parameters())
    parameters.update(conninfo_to_dict(os.environ.get("DATABASE_URL", "")))
    variables = {p.keyword.decode(): p.envvar.decode() for p in pq.Conninfo.get_defaults() if p.envvar}
    env = os.environ.copy()
    for key, value in parameters.items():
        if key in variables:
            env[variables[key]] = value
    with tempfile.NamedTemporaryFile(dir=directory, prefix=".schema-") as temp:
        subprocess.run(
            [
                "pg_dump",
                "--no-password",
                "--no-owner",
                "--no-acl",
                "--format=custom",
                "--schema=xarchive",
                # Keep definitions for foreign keys, never copy site credentials or sessions.
                "--exclude-table-data=xarchive.site_*",
                "--snapshot",
                snapshot,
                "--file",
                temp.name,
            ],
            env=env,
            check=True,
        )
        manifest["databaseDump"] = {
            "purpose": "schema inspection and database diagnostics",
            "applicationRestore": "Use worker.cli restore on the complete ZIP with the latest independent deletion journal.",
            "sha256": hashlib.file_digest(temp, "sha256").hexdigest(),
            "migrations": [
                r["name"]
                for r in db.execute("SELECT name FROM public.xarchive_migrations ORDER BY name")
            ],
        }
        archive.write(temp.name, "database.dump")


def export_database_bundle(path):
    # Acquire the writer lock before the repeatable-read snapshot is taken.
    # The session-level lock is released by closing this dedicated connection.
    with connect() as db:
        db.autocommit = True
        db.execute("SELECT pg_advisory_lock(%s)", (LOCK,))
        with db.transaction():
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            return export_bundle(db, path, database_dump=True)


def verify_bundle(path):
    with zipfile.ZipFile(path) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        if manifest.get("format") not in (1, 2, 3):
            raise ValueError("Unknown backup format")
        metadata = archive_files(manifest)
        checks = {name + ".jsonl": manifest["metadata"][name] for name in metadata}
        objects = manifest["objects"]
        for sha, size in objects.items():
            if not re.fullmatch(r"[a-f0-9]{64}", sha) or type(size) is not int or size < 0:
                raise ValueError("Invalid object manifest")
            name = "objects/" + sha
            if archive.getinfo(name).file_size != size:
                raise ValueError("Incorrect object size: " + name)
            checks[name] = sha
        if "databaseDump" in manifest:
            checks["database.dump"] = manifest["databaseDump"]["sha256"]
        names = archive.namelist()
        if len(names) != len(set(names)) or set(names) != set(checks) | {"manifest.json"}:
            raise ValueError("Backup file list does not match its manifest")
        for name, sha in checks.items():
            with archive.open(name) as entry:
                if hashlib.file_digest(entry, "sha256").hexdigest() != sha:
                    raise ValueError("Invalid backup checksum: " + name)
        for name in ("media", "profiles"):
            if name not in metadata:
                continue
            with archive.open(name + ".jsonl") as entry:
                for line in entry:
                    if json.loads(line)["sha"] not in objects:
                        raise ValueError("Backup lacks a referenced media object")
    return {
        "verifiedFiles": len(checks),
        "objects": len(objects),
        "databaseDump": "databaseDump" in manifest,
    }
