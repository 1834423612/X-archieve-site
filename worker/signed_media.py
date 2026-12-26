"""Issue short-lived GET/HEAD access to one verified object from the configured bucket."""

import hashlib
import hmac
import os
import re
import time


def signed_url(replica):
    origin = os.getenv("R2_SIGNED_ORIGIN", "").rstrip("/")
    secret = os.getenv("R2_SIGNING_SECRET", "")
    key = replica.get("location_key", "")
    if (
        replica.get("backend") != "r2"
        or not os.getenv("R2_BUCKET")
        or replica.get("storage_name") != os.getenv("R2_BUCKET")
        or len(secret) < 32
        or not re.fullmatch(r"https://[a-z0-9-]+(?:\.[a-z0-9-]+)+", origin)
        or not re.fullmatch(r"objects/[a-f0-9]{2}/[a-f0-9]{64}/[a-f0-9]{32}", key)
    ):
        return None
    url = f"{origin}/{key}"
    expires = int(time.time()) + 900
    signature = hmac.new(secret.encode(), f"{url}\n{expires}".encode(), hashlib.sha256).hexdigest()
    return f"{url}?expires={expires}&sig={signature}"
