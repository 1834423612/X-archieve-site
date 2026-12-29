"""Issue short-lived GET/HEAD access to one verified object from the configured bucket."""

import hashlib
import hmac
import os
import re
import time
from collections import OrderedDict
from datetime import UTC, datetime
from functools import lru_cache
from threading import Lock

from .media import bucket_client


_preview_lock = Lock()
_MAX_LINKS = 16384


@lru_cache(maxsize=1)
def _signer(account, access, secret):
    # Credential rotation also replaces the cache of already issued URLs.
    return bucket_client(), OrderedDict()


def _direct_url(account, access, secret, bucket, key):
    raw = os.getenv("R2_PREVIEW_TTL_SECONDS", "")
    ttl = int(raw) if re.fullmatch(r"[0-9]{1,5}", raw) else 0
    if not 60 <= ttl <= 86400:
        ttl = 3600

    # No database, network or access decisions inside the lock. A cache miss
    # signs locally once, even for simultaneous requests for the same asset.
    with _preview_lock:
        client, links = _signer(account, access, secret)
        identity = (bucket, key, ttl)
        now = int(time.time())
        cached = links.get(identity)
        if cached:
            issued, refresh_at, url = cached
            if issued <= now < refresh_at:
                links.move_to_end(identity)
                return url

        # The absolute browser deadline must not slide on a later Range read.
        # Leave time for the browser to follow the redirect before expiry.
        refresh_at = now + ttl - min(60, ttl // 10)
        url = client.generate_presigned_url(
            "get_object",
            Params={
                "Bucket": bucket, "Key": key,
                "ResponseCacheControl": "private, must-revalidate",
                "ResponseExpires": datetime.fromtimestamp(refresh_at, UTC),
            },
            ExpiresIn=ttl,
        )
        links[identity] = (now, refresh_at, url)
        links.move_to_end(identity)
        if len(links) > _MAX_LINKS:
            links.popitem(last=False)
        return url


def signed_url(replica, *, member=False, method="GET"):
    origin = os.getenv("R2_SIGNED_ORIGIN", "").rstrip("/")
    secret = os.getenv("R2_SIGNING_SECRET", "")
    key = replica.get("location_key", "")
    if (
        replica.get("backend") != "r2"
        or not os.getenv("R2_BUCKET")
        or replica.get("storage_name") != os.getenv("R2_BUCKET")
        or not re.fullmatch(r"objects/[a-f0-9]{2}/[a-f0-9]{64}/[a-f0-9]{32}", key)
    ):
        return None
    mode = os.getenv("R2_READ_MODE") or ("direct" if os.getenv("ARCHIVE_STORAGE") == "r2" else "worker")
    if mode == "direct":
        account, access, credential = (os.getenv(k, "") for k in (
            "R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY",
        ))
        if (method != "GET" or not re.fullmatch("[a-fA-F0-9]{32}", account)
                or not access or not credential):
            return None
        return _direct_url(account, access, credential, replica["storage_name"], key)
    if (mode != "worker" or member or len(secret) < 32
            or not re.fullmatch(r"https://[a-z0-9-]+(?:\.[a-z0-9-]+)+", origin)):
        return None
    url = f"{origin}/{key}"
    expires = int(time.time()) + 900
    signature = hmac.new(secret.encode(), f"{url}\n{expires}".encode(), hashlib.sha256).hexdigest()
    return f"{url}?expires={expires}&sig={signature}"
