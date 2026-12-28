"""Authenticated control channel for Cloudflare transfers. No media payloads here."""
import contextlib
import json
import math
import os
import re

import urllib3
from botocore.exceptions import ClientError

from . import media


def configured():
    return bool(os.getenv("ARCHIVE_MEDIA_WORKER_URL") or os.getenv("ARCHIVE_MEDIA_WORKER_TOKEN"))


class EdgeError(ValueError):
    def __init__(self, code, retryable=False, retry_after=0):
        self.code = "edge_" + code.lower()
        self.retryable = retryable
        self.retry_after = retry_after
        super().__init__(self.code)


class Client:
    def __init__(self):
        endpoint = os.getenv("ARCHIVE_MEDIA_WORKER_URL", "")
        self.token = os.getenv("ARCHIVE_MEDIA_WORKER_TOKEN", "")
        self.bucket = os.getenv("R2_BUCKET")
        if (os.getenv("ARCHIVE_STORAGE") != "r2" or not self.bucket
                or not re.fullmatch(r"https://[a-zA-Z0-9.-]+/?", endpoint)
                or not re.fullmatch(r"[!-~]{32,512}", self.token)):
            raise EdgeError("CONFIG")
        host = endpoint.removeprefix("https://").rstrip("/")
        clients = media._connections.get()
        self.owned = clients is None
        if clients is not None and "ingest" in clients:
            previous, pool = clients["ingest"]
            if previous == host:
                self.pool = pool
                return
            clients.pop("ingest")
            pool.close()
        self.pool = urllib3.HTTPSConnectionPool(
            host, port=443, timeout=urllib3.Timeout(connect=8, read=510), retries=False,
        )
        if clients is not None:
            clients["ingest"] = (host, self.pool)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        if self.owned:
            self.pool.close()

    def call(self, action, body):
        # Use one connection for staging and publication. Never forward site
        # cookies or follow a redirect carrying the transfer credential.
        try:
            response = self.pool.urlopen(
                "POST", "/v1/" + action, redirect=False, retries=False, preload_content=False,
                headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json",
                         "Accept-Encoding": "identity"},
                body=json.dumps({**body, "bucket": self.bucket}).encode(),
                timeout=urllib3.Timeout(connect=8, read=5 if action == "discard" else 510),
            )
            try:
                raw = response.read(8193, decode_content=False)
                status = response.status
            finally:
                response.close()
                response.release_conn()
        except (urllib3.exceptions.HTTPError, OSError):
            raise EdgeError("UNREACHABLE", True) from None
        if status in (401, 403):
            raise EdgeError("AUTH")
        if status == 429:
            delay = str(response.headers.get("Retry-After", ""))
            raise EdgeError("BUSY", True, min(int(delay), 86400) if re.fullmatch(r"[0-9]{1,9}", delay) else 0)
        if status >= 500 and re.search(rb"\b(?:error code:|error)\s*1102\b", raw, re.IGNORECASE):
            raise EdgeError("RESOURCE_LIMIT", True)
        if status >= 500 and (len(raw) > 8192 or not raw.lstrip().startswith(b"{")):
            raise EdgeError(f"HTTP_{status}", True)
        if len(raw) > 8192 or 300 <= status < 400:
            raise EdgeError("PROTOCOL")
        try:
            result = json.loads(raw)
        except (ValueError, RecursionError):
            raise EdgeError("PROTOCOL", status >= 500) from None
        if not isinstance(result, dict):
            raise EdgeError("PROTOCOL")
        if status != 200:
            error = result.get("error")
            if isinstance(error, dict):
                code = error.get("code")
                delay = error.get("retryAfter", 0)
                if (isinstance(code, str) and re.fullmatch("[A-Z0-9_]{1,40}", code)
                        and type(delay) is int and 0 <= delay <= 86400):
                    raise EdgeError(code, error.get("retryable") is True, delay)
            raise EdgeError("PROTOCOL", status >= 500)
        return result

    def stage(self, variant):
        url, kind = variant["source_url"], variant["media_kind"]
        parts = media.validated_url(url)
        if kind in ("video", "animated_gif"):
            if parts.hostname != "video.twimg.com" or not parts.path.lower().endswith(".mp4"):
                raise EdgeError("MP4_REQUIRED")
        elif kind != "image" or parts.hostname == "video.twimg.com":
            raise EdgeError("INVALID_FORMAT")
        limit = int(os.getenv("ARCHIVE_MAX_MEDIA_BYTES", "536870912"))
        receipt = self.call("stage", {"url": url, "kind": kind, "limit": limit})
        return Staged(self, receipt, kind, limit)

    def probe(self):
        """Compare the actual binding with the configured S3 bucket without accessing X."""
        receipt = self.call("probe", {})
        stage = receipt.get("stage")
        if not isinstance(stage, str) or not re.fullmatch("[0-9a-f]{32}", stage):
            raise EdgeError("PROTOCOL")
        try:
            stored = self.head("__xmedia_tmp/" + stage)
            if (stored.get("ContentLength") != 32 or not receipt.get("etag")
                    or stored.get("ETag", "").strip('"') != receipt["etag"]):
                raise EdgeError("WRONG_BUCKET")
            limit = receipt.get("maxBytes")
            if type(limit) is not int or limit < 1:
                raise EdgeError("PROTOCOL")
            return limit
        finally:
            self.call("discard", {"stage": stage})

    def head(self, key):
        # A bucket name alone does not prove the R2 binding points to this
        # bucket. Check through the archive's independent S3 connection.
        try:
            return media.bucket_client().head_object(Bucket=self.bucket, Key=key)
        except ClientError as exc:
            if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") in (403, 404):
                raise EdgeError("WRONG_BUCKET") from None
            raise


class Staged:
    """A temporary object has no archive visibility or final object key."""
    def __init__(self, client, receipt, kind, limit):
        self.client = client
        self.stage = receipt.get("stage")
        sha, size, mime = (receipt.get(k) for k in ("sha256", "bytes", "mime"))
        width, height, duration, codec = (receipt.get(k) for k in ("width", "height", "duration", "codec"))
        if not (isinstance(self.stage, str) and re.fullmatch("[0-9a-f]{32}", self.stage)
                and isinstance(sha, str) and re.fullmatch("[0-9a-f]{64}", sha)
                and type(size) is int and 0 < size <= limit
                and type(width) is int and type(height) is int and min(width, height) > 0):
            raise EdgeError("INVALID_METADATA")
        if kind == "image":
            if (mime not in ("image/png", "image/jpeg", "image/gif", "image/avif", "image/webp")
                    or duration is not None or codec is not None or max(width, height) > 65535
                    or width * height > 100_000_000):
                raise EdgeError("INVALID_IMAGE")
        elif (mime != "video/mp4" or max(width, height) > 8192 or width * height > 34_000_000
              or codec not in ("h264", "hevc", "av1", "vp9", "mpeg4")
              or type(duration) not in (int, float) or not 0 < duration < math.inf):
            raise EdgeError("INVALID_VIDEO")
        self.inspection = sha, size, mime, (width, height, duration, codec)
        self.published = False

    def publish(self, replica):
        sha, size, mime, _ = self.inspection
        media._managed_location(replica)
        if (replica["backend"] != "r2" or replica["storage_name"] != self.client.bucket
                or replica["object_sha256"] != sha):
            raise EdgeError("WRONG_BUCKET")
        key = replica["location_key"]
        expected = {"key": key, "bytes": size, "mime": mime, "sha256": sha}
        result = self.client.call("publish", {"stage": self.stage, **expected})
        etag = result.get("etag")
        if (any(result.get(k) != v for k, v in expected.items()) or not isinstance(etag, str)
                or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", etag)):
            raise EdgeError("RECEIPT_MISMATCH")
        stored = self.client.head(key)
        if (stored.get("ETag", "").strip('"') != etag or stored.get("ContentLength") != size
                or stored.get("ContentType") != mime or stored.get("Metadata", {}).get("sha256") != sha):
            raise EdgeError("OBJECT_MISMATCH")
        self.published = True
        return etag

    def discard(self):
        # Backup expiry on __xmedia_tmp/ handles a process crash or a lost reply.
        if not self.published:
            with contextlib.suppress(EdgeError):
                self.client.call("discard", {"stage": self.stage})


if __name__ == "__main__":
    try:
        with Client() as client:
            limit = client.probe()
    except EdgeError as exc:
        raise SystemExit(f"媒体 Worker 检查失败（{exc.code}）") from None
    except Exception as exc:
        raise SystemExit(f"请检查 R2 配置和网络（{type(exc).__name__}）") from None
    print(f"媒体 Worker 与 R2 桶核验通过，Worker 上限 {limit // 1048576} MiB。")
