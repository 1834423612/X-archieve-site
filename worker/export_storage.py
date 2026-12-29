"""Private R2 generations for the short-lived, authenticated offline reader."""

import contextlib
import os
import re
from datetime import UTC, datetime
from uuid import UUID, uuid4

from boto3.s3.transfer import TransferConfig
from botocore.exceptions import BotoCoreError, ClientError
from flask import Response, abort, request

from .media import bucket_client, media_connections
from .streaming import serve_bytes

DAY = 86400
PREFIX = "offline-packages/"
KEY = re.compile(
    PREFIX + r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}/[a-f0-9]{32}\.zip"
)
STORAGE_ERRORS = (BotoCoreError, ClientError, OSError, KeyError, ValueError)


def disposition(account_id):
    # X user IDs are numeric. Never include a mutable display name in a header.
    uid = account_id if re.fullmatch("[0-9]+", account_id) else "offline"
    return f'attachment; filename="archive-{uid}.zip"'


def managed(row):
    key = row["r2_key"]
    return (
        os.getenv("ARCHIVE_STORAGE") == "r2"
        and row["r2_bucket"] == os.getenv("R2_BUCKET")
        and KEY.fullmatch(key) is not None
        and key.startswith(f"{PREFIX}{row['export_id']}/")
    )


def upload(eid, path, account_id):
    bucket = os.environ["R2_BUCKET"]
    if os.getenv("ARCHIVE_STORAGE") != "r2" or not bucket:
        raise ValueError("Unconfigured R2 export storage")
    key = f"{PREFIX}{UUID(str(eid))}/{uuid4().hex}.zip"
    with media_connections():
        client = bucket_client()
        try:
            client.upload_file(
                str(path),
                bucket,
                key,
                ExtraArgs={
                    "ContentType": "application/zip",
                    "ContentDisposition": disposition(account_id),
                    "CacheControl": "private, no-store",
                },
                Config=TransferConfig(
                    max_concurrency=3, multipart_chunksize=16 * 1024 * 1024
                ),
            )
            if (
                client.head_object(Bucket=bucket, Key=key)["ContentLength"]
                != path.stat().st_size
            ):
                raise ValueError("Incomplete R2 reading export")
        except Exception:
            # A different lease never uses this generation. Bucket lifecycle
            # covers a crash or a lost acknowledgement during the cleanup.
            with contextlib.suppress(*STORAGE_ERRORS):
                client.delete_object(Bucket=bucket, Key=key)
            raise
    return bucket, key


def download(row):
    if not managed(row):
        abort(503)
    params = {"Bucket": row["r2_bucket"], "Key": row["r2_key"]}
    size = row["size_bytes"]
    try:
        with contextlib.ExitStack() as stack:
            client = stack.enter_context(contextlib.closing(bucket_client()))
            if request.method == "HEAD":
                # Preflight stays same-origin. A cross-origin redirect here
                # would turn a normal click into a CORS-protected fetch.
                if client.head_object(**params)["ContentLength"] != size:
                    abort(410)
            elif os.getenv("R2_READ_MODE", "direct") == "direct":
                remaining = int((row["expires_at"] - datetime.now(UTC)).total_seconds())
                if remaining <= 0:
                    abort(410)
                url = client.generate_presigned_url(
                    "get_object", Params=params, ExpiresIn=min(60, remaining)
                )
                return Response(status=307, headers={"Location": url})

            def open_stream(start, end):
                return client.get_object(**params, Range=f"bytes={start}-{end}")["Body"]

            response = serve_bytes(size, "application/zip", open_stream)
            response.headers["Content-Disposition"] = disposition(row["account_id"])
            response.call_on_close(stack.pop_all().close)
            return response
    except ClientError as exc:
        if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 404:
            abort(410)
        abort(503)
    except STORAGE_ERRORS:
        abort(503)


def discard(rows):
    """Only ever request exact, retired generations from this site's bucket."""
    objects = [{"Key": row["r2_key"]} for row in rows if managed(row)]
    if not objects:
        return []
    with media_connections():
        response = bucket_client().delete_objects(
            Bucket=os.environ["R2_BUCKET"], Delete={"Objects": objects}
        )
    deleted = {entry["Key"] for entry in response.get("Deleted", [])}
    return [item["Key"] for item in objects if item["Key"] in deleted]
