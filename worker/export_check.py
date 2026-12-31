"""Explicit operator check of the R2 ZIP path. No user content or scheduled traffic."""

import hashlib
import json
import os
import tempfile
from contextlib import ExitStack, closing
from pathlib import Path
from uuid import uuid4
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile

from psycopg import Error as DatabaseError

from . import edge_media, export_budget, export_pack, export_storage
from .portable import verify_reader


def check():
    bucket = os.getenv("R2_BUCKET")
    if (
        not bucket
        or os.getenv("ARCHIVE_STORAGE") != "r2"
        or not edge_media.configured()
    ):
        raise export_budget.PackError("export_config")
    data = os.urandom(64 * 1024)
    sha = hashlib.sha256(data).hexdigest()
    source = f"objects/{sha[:2]}/{sha}/{uuid4().hex}"
    prefix = f"{export_storage.PREFIX}{uuid4()}/"
    key = prefix + uuid4().hex + ".zip"
    name = "objects/" + sha + ".bin"
    refs = {
        name: {
            "backend": "r2",
            "storage_name": bucket,
            "object_sha256": sha,
            "location_key": source,
            "size_bytes": len(data),
            "provider_etag": None,
        }
    }
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "probe.zip"
        files = {name: sha}
        with ZipFile(path, "w", compression=ZIP_DEFLATED) as z:
            for f in (
                "index.html",
                "events.jsonl",
                "reader.js",
                "reader.css",
                "data.js",
            ):
                files[f] = hashlib.sha256(f.encode()).hexdigest()
                z.writestr(f, f)
            z.writestr(
                "manifest.json",
                json.dumps(
                    {
                        "format": "xarchive-reader-v1",
                        "events": 0,
                        "files": files,
                    }
                ),
            )
        layout = export_pack.plan(bucket, path, refs)
        # Reserve all operations before creating the first object, including
        # the synthetic fixture, readback, ListObjects and ListMultipartUploads.
        usage = layout.usage
        ticket = export_budget.reserve(
            export_budget.Usage(
                usage.bytes + len(data),
                usage.calls,
                usage.writes + 3,
                usage.reads + 1,
            )
        )
        with (
            edge_media.Client() as edge,
            closing(export_pack.bucket_client(single_attempt=True)) as s3,
        ):
            with ExitStack() as cleanup:
                ticket.check()
                s3.put_object(
                    Bucket=bucket,
                    Key=source,
                    Body=data,
                    IfNoneMatch="*",
                    ContentType="application/octet-stream",
                    CacheControl="private, no-store",
                )
                cleanup.callback(s3.delete_object, Bucket=bucket, Key=source)
                _, _, size = export_pack._send(
                    s3,
                    edge,
                    ticket,
                    layout,
                    path,
                    bucket,
                    key,
                    "0",
                    ticket.check,
                )
                cleanup.callback(s3.delete_object, Bucket=bucket, Key=key)
                ticket.check()
                with closing(s3.get_object(Bucket=bucket, Key=key)["Body"]) as body:
                    copy = body.read(size + 1)
                if len(copy) != size:
                    raise export_budget.PackError("export_storage")
                path.write_bytes(copy)
                verified = verify_reader(path)
            ticket.check()
            if s3.list_objects_v2(Bucket=bucket, Prefix=prefix).get(
                "KeyCount", 0
            ) or s3.list_multipart_uploads(Bucket=bucket, Prefix=prefix).get("Uploads"):
                raise export_budget.PackError("export_cleanup")
    return {
        "files": verified["verifiedFiles"],
        "calls": usage.calls,
        "bytes": size,
        "cleaned": True,
    }


if __name__ == "__main__":
    try:
        print(json.dumps(check()))
    except (DatabaseError, BadZipFile, *export_storage.STORAGE_ERRORS) as exc:
        # Do not log credentials, endpoint URLs, or R2 upload IDs.
        code = (
            exc.code
            if isinstance(exc, (edge_media.EdgeError, export_budget.PackError))
            else type(exc).__name__
        )
        raise SystemExit(f"Export check failed ({code})") from None
