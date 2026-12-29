"""Recognize Cloudflare's own quota page, never numbers in a JSON provider response."""

import re
from time import time


def daily_wait(status, body):
    if status < 400 or not isinstance(body, bytes):
        return 0
    if not re.search(
        rb"^\s*(?:error code:|error)\s*1027\b|"
        rb"<(?:span|div)\b[^>]*\bcf-error-code\b[^>]*>\s*1027\s*<|"
        rb"<title>\s*(?:cloudflare\s+)?error\s+1027\b",
        body[:8192], re.I,
    ):
        return 0
    # Workers Free resets at 00:00 UTC, independent of the server timezone.
    return 86400 - int(time()) % 86400
