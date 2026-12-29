"""Read-only bucket inventory. A digest in a key is a claim, not a content check."""

import os
import re
from contextlib import closing
from datetime import UTC, datetime
from typing import NamedTuple

from .database import connect
from .export_storage import KEY as EXPORT_KEY
from .media import bucket_client


class Replica(NamedTuple):
    replica_id: int
    sha: str
    size: int
    state: str
    retired: bool
    referenced: bool

    @property
    def category(self):
        if self.retired:
            return "retired"
        if self.state == "pending":
            return "pending"
        if self.state != "verified":
            return "otherState"
        return "referenced" if self.referenced else "unreferenced"


def _snapshot(bucket):
    # Close the transaction before any request to object storage.
    with connect() as db:
        db.execute("SET TRANSACTION READ ONLY")
        rows = db.execute(
            """SELECT r.location_key,r.replica_id,r.object_sha256,o.size_bytes,r.state,
                      r.retired,refs.sha256 IS NOT NULL AS referenced
               FROM object_replicas r JOIN objects o ON o.sha256=r.object_sha256
               LEFT JOIN (SELECT DISTINCT sha256 FROM object_references) refs ON refs.sha256=o.sha256
               WHERE r.backend='r2' AND r.storage_name=%s""",
            (bucket,),
        )
        return {
            row["location_key"]: Replica(
                row["replica_id"],
                row["object_sha256"],
                row["size_bytes"],
                row["state"],
                row["retired"],
                row["referenced"],
            )
            for row in rows
        }


def _inventory(client, bucket, started):
    objects = {}
    tokens = set()
    params = {"Bucket": bucket, "MaxKeys": 1000}
    while True:
        page = client.list_objects_v2(**params)
        contents = page.get("Contents", [])
        if page.get("KeyCount", len(contents)) != len(contents):
            raise ValueError("Incomplete object listing")
        for item in contents:
            key, size = item["Key"], item["Size"]
            if (
                not isinstance(key, str)
                or not key
                or key in objects
                or type(size) is not int
                or size < 0
            ):
                raise ValueError("Invalid object listing")
            modified = item.get("LastModified")
            objects[key] = (size, modified is not None and modified >= started)
        if page.get("IsTruncated") is False:
            return objects, len(tokens) + 1
        token = page.get("NextContinuationToken")
        if (
            page.get("IsTruncated") is not True
            or not isinstance(token, str)
            or not token
            or token in tokens
        ):
            raise ValueError("Incomplete object listing")
        tokens.add(token)
        params["ContinuationToken"] = token


def _path_hash(key):
    match = re.fullmatch(r"objects/([0-9a-f]{2})/([0-9a-f]{64})/[0-9a-f]{32}", key)
    return match[2] if match and match[2].startswith(match[1]) else None


def _compare(before, listed, after):
    # Listed objects partition into the first nine categories. Discrepancies
    # and duplicate path digests overlap them. Missing bytes use expected sizes.
    categories = (
        "referenced",
        "unreferenced",
        "retired",
        "pending",
        "otherState",
        "unknown",
        "changedDuringScan",
        "workerTemporary",
        "offlinePackages",
        "listed",
        "registered",
        "unknownCanonical",
        "pathMismatch",
        "sizeMismatch",
        "duplicateObjects",
        "sameSizeHashExtras",
        "missing",
        "notListedRetired",
        "notListedPending",
        "notListedOther",
        "changedNotListed",
    )
    report = {name: {"count": 0, "bytes": 0} for name in categories}

    def add(name, size, count=1):
        report[name]["count"] += count
        report[name]["bytes"] += size

    groups = {}
    sizes = set()
    for key, (size, recent) in listed.items():
        add("listed", size)
        row = after.get(key)
        if row != before.get(key) or (not row and recent):
            add("changedDuringScan", size)
            continue
        if not row and re.fullmatch(r"__xmedia_tmp/[0-9a-f]{32}", key):
            add("workerTemporary", size)
            continue
        if not row and EXPORT_KEY.fullmatch(key):
            add("offlinePackages", size)
            continue
        digest = _path_hash(key)
        if row:
            add(row.category, size)
            if digest != row.sha:
                add("pathMismatch", size)
            if size != row.size:
                add("sizeMismatch", size)
        else:
            add("unknown", size)
            if digest:
                add("unknownCanonical", size)
        if digest:
            count, total = groups.get(digest, (0, 0))
            groups[digest] = (count + 1, total + size)
            if (digest, size) in sizes:
                add("sameSizeHashExtras", size)
            sizes.add((digest, size))

    report["duplicateHashes"] = 0
    for count, total in groups.values():
        if count > 1:
            report["duplicateHashes"] += 1
            add("duplicateObjects", total, count)
    absent = {
        "retired": "notListedRetired",
        "pending": "notListedPending",
        "otherState": "notListedOther",
    }
    for key, row in after.items():
        add("registered", row.size)
        if key not in listed:
            name = (
                absent.get(row.category, "missing")
                if row == before.get(key)
                else "changedNotListed"
            )
            add(name, row.size)
    for key, row in before.items():
        if key not in after and key not in listed:
            add("changedNotListed", row.size)
    return report


def audit_r2():
    bucket = os.getenv("R2_BUCKET", "")
    if os.getenv("ARCHIVE_STORAGE") != "r2" or not bucket or bucket.strip() != bucket:
        raise ValueError("Set ARCHIVE_STORAGE=r2 and R2_BUCKET")
    started = datetime.now(UTC).replace(microsecond=0)
    before = _snapshot(bucket)
    with closing(bucket_client()) as client:
        listed, pages = _inventory(client, bucket, started)
    after = _snapshot(bucket)
    return {"pages": pages, **_compare(before, listed, after)}
