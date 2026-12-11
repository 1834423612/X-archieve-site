"""Record-scoped provider evidence. Nested posts are retained separately under their own ID."""

import re
from urllib.parse import urlsplit, urlunsplit

EVIDENCE_SOURCES = {"fxembed", "twitterapi", "muse-xkit-fxembed", "muse-xkit-rsshub"}

SENSITIVE = re.compile(
    r"cookie|authorization|password|api.?key|access.?token|auth.?token|secret|signature|x-amz-|credential|refresh.?token|bearer|^ct0$",
    re.I,
)
RELATED = {
    "quote",
    "quoted_tweet",
    "retweeted_tweet",
    "reposted_status",
    "quoted_status",
    "retweeted_status",
    "thread",
    "conversation",
}


def sanitize(value, nested=False):
    if isinstance(value, dict):
        if (
            nested
            and value.get("id")
            and ("text" in value or value.get("type") in ("status", "tombstone"))
        ):
            return {"id": str(value["id"])}
        result = {}
        for k, v in value.items():
            if SENSITIVE.search(k):
                continue
            if k in RELATED:
                if isinstance(v, dict) and v.get("id"):
                    result[k] = {"id": str(v["id"])}
            else:
                result[k] = sanitize(v, True)
        return result
    if isinstance(value, list):
        return [sanitize(v, True) for v in value]
    if isinstance(value, str) and value.startswith(("https://", "http://")):
        url = urlsplit(value)
        if url.username or url.password:
            return None
        if SENSITIVE.search(url.query):
            return urlunsplit((url.scheme, url.netloc, url.path, "", ""))
    return value
