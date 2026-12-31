"""Authenticated control channel for Cloudflare transfers. No media payloads here."""
import contextlib
import json
import math
import os
import re
import socket
from time import monotonic

import urllib3
from botocore.exceptions import ClientError

from . import media
from .cf_limits import daily_wait


def configured():
    return bool(os.getenv("ARCHIVE_MEDIA_WORKER_URL") or os.getenv("ARCHIVE_MEDIA_WORKER_TOKEN"))


class EdgeError(ValueError):
    def __init__(self, code, retryable=False, retry_after=0):
        self.code = "edge_" + code.lower()
        self.retryable = retryable
        self.retry_after = retry_after
        super().__init__(self.code)


def open_channel(host, token):
    # A preconnected socket disables redirects even to another path on the
    # same host. The wss client verifies the certificate against the URL.
    try:
        from websockets.exceptions import InvalidStatus, WebSocketException
        from websockets.sync.client import connect
    except ImportError:
        return None  # A rolling upgrade can start before pip finishes.
    try:
        with socket.create_connection((host, 443), timeout=8) as tcp:
            return connect(
                "wss://" + host + "/v1/channel", sock=tcp, proxy=None, compression=None,
                additional_headers={"Authorization": "Bearer " + token},
                open_timeout=10, close_timeout=1, max_size=8192, max_queue=2,
            )
    except InvalidStatus as exc:
        status = exc.response.status_code
        if wait := daily_wait(status, bytes(exc.response.body or b"")):
            raise EdgeError("DAILY_LIMIT", True, wait) from None
        if status in (401, 403):
            raise EdgeError("AUTH") from None
        if status == 429:
            delay = exc.response.headers.get("Retry-After", "")
            raise EdgeError("BUSY", True, int(delay) if re.fullmatch("[0-9]{1,5}", delay) else 60) from None
        return None
    except (WebSocketException, OSError, ValueError):
        # No command sent. The v1 HTTP endpoint may still be available.
        return None


class ImageChannel:
    """One synchronous, bounded control connection per download lane."""

    def __init__(self):
        self.ws = None
        self.retry_at = 0

    def close(self):
        if self.ws is not None:
            with contextlib.suppress(Exception):
                self.ws.close()
            self.ws = None

    def expire(self, now):
        if self.ws is not None and (self.seq >= 11 or now >= self.expires):
            self.close()

    def ready(self, host, token):
        now = monotonic()
        if now < self.retry_at:
            return False
        self.expire(now)
        if self.ws is None:
            self.ws = open_channel(host, token)
            if self.ws is None:
                self.retry_at = now + 900
                return False
            self.seq = 0
            self.expires = now + 90
        return True

    def exchange(self, action, body):
        self.seq += 1
        try:
            self.ws.send(json.dumps({"id": self.seq, "action": action, "body": body}))
            packet = json.loads(self.ws.recv(timeout=5 if action == "discard" else 510))
            if (type(packet.get("id")) is not int or packet["id"] != self.seq
                    or type(packet.get("status")) is not int or not 100 <= packet["status"] <= 599
                    or not isinstance(packet.get("body"), dict)):
                raise ValueError()
            return packet["status"], packet["body"]
        except Exception:
            # The command may already have reached R2. Let the fenced job
            # retry over HTTP, never resend inline or assume a 1102.
            self.close()
            self.retry_at = monotonic() + 300
            raise EdgeError("CHANNEL", True) from None


def expire_channel():
    clients = media._connections.get()
    if clients and "channel" in clients:
        clients["channel"][1].expire(monotonic())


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
        self.host = host
        self.channel = None
        self.allow_channel = os.getenv("ARCHIVE_MEDIA_CHANNEL", "1") != "0"
        self.cleanup = True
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

    def end_group(self):
        if self.channel is not None:
            self.channel.close()
            self.channel = None

    def start_group(self, size):
        """A dedicated pack client reserves one request per group up front."""
        self.end_group()
        if size == 1:
            return
        if not 2 <= size <= 10:
            raise EdgeError("CONFIG")
        channel = ImageChannel()
        if not channel.ready(self.host,self.token):
            # Never turn a failed Upgrade into an unbudgeted HTTP request.
            raise EdgeError("CHANNEL")
        self.channel = channel

    def call(self, action, body):
        clients = media._connections.get()
        if (clients is not None and action == "stage" and body.get("kind") == "image" and self.allow_channel):
            identity = (self.host, self.bucket, self.token)
            previous, channel = clients.get("channel", (None, None))
            if previous != identity:
                if channel:
                    channel.close()
                channel = ImageChannel()
                clients["channel"] = (identity, channel)
            if channel.ready(self.host, self.token):
                self.channel = channel
        try:
            if self.channel:
                status, result = self.channel.exchange(action, {**body, "bucket": self.bucket})
                return self._result(status, result)
            return self._http(action, body)
        except EdgeError as exc:
            if exc.code in ("edge_daily_limit", "edge_channel"):
                self.cleanup = False
            raise

    def _http(self, action, body):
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
        if wait := daily_wait(status, raw):
            raise EdgeError("DAILY_LIMIT", True, wait)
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
        return self._result(status, result)

    @staticmethod
    def _result(status, result):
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
        limit = media.max_media_bytes(kind)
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
        if not self.published and self.client.cleanup:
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
