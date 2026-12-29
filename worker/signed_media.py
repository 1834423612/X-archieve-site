"""Issue short-lived GET/HEAD access to one verified object from the configured bucket."""

import hashlib
import hmac
import os
import re
import time
from datetime import UTC, datetime
from functools import lru_cache

from .media import bucket_client


@lru_cache(maxsize=1)
def _signer(account, access, secret):
    # Signing is local. Don't create a new S3 client per image or per Range.
    return bucket_client()


@lru_cache(maxsize=4096)
def _link(client, bucket, key, window):
    # The URL stays stable across Range requests and page remounts. An
    # absolute Expires header prevents a late cache fill outliving the grant.
    return client.generate_presigned_url(
        "get_object",
        Params={
            "Bucket": bucket, "Key": key,
            "ResponseCacheControl": "private, must-revalidate",
            "ResponseExpires": datetime.fromtimestamp((window + 2) * 300, UTC),
        },
        ExpiresIn=900,
    )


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
        return _link(_signer(account, access, credential), replica["storage_name"], key, int(time.time()) // 300)
    if (mode != "worker" or member or len(secret) < 32
            or not re.fullmatch(r"https://[a-z0-9-]+(?:\.[a-z0-9-]+)+", origin)):
        return None
    url = f"{origin}/{key}"
    expires = int(time.time()) + 900
    signature = hmac.new(secret.encode(), f"{url}\n{expires}".encode(), hashlib.sha256).hexdigest()
    return f"{url}?expires={expires}&sig={signature}"
