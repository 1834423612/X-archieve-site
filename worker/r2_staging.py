"""Audit orphaned ingest stages. Never target archive keys or resumable user uploads."""

import argparse
import contextlib
import json
import os
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

from botocore.exceptions import ClientError

from .database import connect
from .media import bucket_client

PREFIX = "__xmedia_tmp/"
STAGE = re.compile(PREFIX + r"[a-f0-9]{32}")
MAX_ITEMS = 1000


def review(client, bucket, now, objects, uploads, *, apply=False):
    """Use the last part, not just the initiation date, to classify incomplete uploads.

    Ingest stages have single-use random IDs, one invocation per upload, no
    resumable cursor and no public reader. A crash may bypass the JS finally.
    A completed key and a multipart ticket are separate R2 resources.
    """
    cutoff = now - timedelta(days=1)

    def old(t):
        return isinstance(t, datetime) and t.tzinfo is not None and t < cutoff

    def inspect(item):
        kind, row = item
        key = row.get("Key")
        if not isinstance(key, str) or not STAGE.fullmatch(key):
            return {"unrecognized": 1}
        try:
            if kind == "upload":
                if not old(row.get("Initiated")) or not row.get("UploadId"):
                    return {"recent_uploads": 1}
                params = {"Bucket": bucket, "Key": key, "UploadId": row["UploadId"]}
                response = client.list_parts(**params)
                parts = response.get("Parts", [])
                if (response.get("IsTruncated") or not isinstance(parts, list)
                        or any(not old(p.get("LastModified")) or type(p.get("Size")) is not int for p in parts)):
                    return {"active_or_partial": 1}
                size = sum(p["Size"] for p in parts)
                if apply:
                    client.abort_multipart_upload(**params)
                return {"idle_uploads": 1, "idle_parts": len(parts), "idle_bytes": size, "aborted": int(apply)}
            if not old(row.get("LastModified")):
                return {"recent_objects": 1}
            params = {"Bucket": bucket, "Key": key}
            head = client.head_object(**params)
            # R2's XML listing includes milliseconds while Last-Modified in
            # the HEAD response can only encode whole seconds. Compare the
            # latter to the exact truncation, never round the age check.
            listed = row["LastModified"]
            checked = head.get("LastModified")
            if (not old(checked) or checked not in (listed, listed.replace(microsecond=0))
                    or not head.get("ETag") or head["ETag"] != row.get("ETag")
                    or type(row.get("Size")) is not int or row["Size"] < 0
                    or head.get("ContentLength") != row["Size"]):
                return {"changed": 1}
            if apply:
                client.delete_object(**params)
            return {"idle_objects": 1, "idle_bytes": row["Size"], "deleted": int(apply)}
        except ClientError as exc:
            if exc.response["Error"]["Code"] in ("NoSuchUpload", "404", "NoSuchKey"):
                return {"already_gone": 1}
            raise

    stats = Counter()
    with ThreadPoolExecutor(max_workers=6) as workers:
        for kind, rows in (("upload", uploads), ("object", objects)):
            for result in workers.map(inspect, ((kind, row) for row in rows)):
                stats.update(result)
    return stats


def inventory(client, bucket, operation, field):
    # Only the first bounded window of each type. A later run can process
    # remaining items. Never list the whole archive during periodic claims.
    paginator = client.get_paginator(operation)
    pages = paginator.paginate(Bucket=bucket, Prefix=PREFIX, PaginationConfig={"MaxItems": MAX_ITEMS})
    return [entry for page in pages for entry in page.get(field, [])][:MAX_ITEMS]


def run(bucket, *, apply=False):
    if not bucket or bucket != os.environ.get("R2_BUCKET") or os.getenv("ARCHIVE_STORAGE") != "r2":
        raise ValueError("Configured R2 bucket required")
    with connect() as db:
        db.execute("SET TRANSACTION READ ONLY")
        if db.execute("""SELECT 1 FROM object_replicas WHERE backend='r2' AND storage_name=%s
                       AND starts_with(location_key,%s) UNION ALL
                       SELECT 1 FROM reading_exports WHERE r2_bucket=%s AND starts_with(r2_key,%s)
                       LIMIT 1""", (bucket, PREFIX, bucket, PREFIX)).fetchone():
            raise ValueError("Refusing maintenance: temporary namespace referenced by archive")
    with contextlib.closing(bucket_client()) as client:
        now = datetime.now(UTC)
        objects = inventory(client, bucket, "list_objects_v2", "Contents")
        uploads = inventory(client, bucket, "list_multipart_uploads", "Uploads")
        results = review(client, bucket, now, objects, uploads, apply=apply)
        return dict(results, mode="apply" if apply else "audit", objects=len(objects), uploads=len(uploads))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--apply", action="store_true", help="Remove only verified stages idle over 24 hours")
    args = parser.parse_args()
    print(json.dumps(run(args.bucket, apply=args.apply), sort_keys=True))
