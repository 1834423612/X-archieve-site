"""Record-scoped provider evidence. Nested posts are retained separately under their own ID."""

import re
from urllib.parse import urlsplit, urlunsplit

EVIDENCE_SOURCES = {"fxembed", "twitterapi", "muse-xkit-fxembed", "muse-xkit-rsshub"}

SENSITIVE = re.compile(
    r"cookie|authorization|password|api.?key|access.?token|auth.?token|secret|signature|x-amz-|credential|refresh.?token|bearer|^ct0$",
    re.IGNORECASE,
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


# Match structured provider metadata, never a display name, handle or post text.
RECOMMENDATIONS = re.compile(
    r"(?:whotofollow|(?:users?|accounts?)?you(?:might|may)like|peopleyoumayknow|"
    r"(?:user|account|follow)?(?:recommend(?:ed|ations?)?|suggest(?:ed|ions?)?)|"
    r"relatedusers?|promoted|advertisement)"
    r"(?:users?|accounts?|posts?|tweets?|module|card|metadata)?\d*",
    re.IGNORECASE,
)


def recommendation_tag(value):
    return isinstance(value, str) and RECOMMENDATIONS.fullmatch(
        value.replace("_", "").replace("-", "")
    )


def is_recommendation(row):
    if not isinstance(row, dict):
        return False
    for key in (
        "type",
        "__typename",
        "entry_id",
        "entryId",
        "itemType",
        "moduleType",
        "displayType",
    ):
        if recommendation_tag(row.get(key)):
            return True
    context = row.get("socialContext") or row.get("social_context")
    if isinstance(context, dict) and recommendation_tag(context.get("type")):
        return True
    return any(
        row.get(key) is True
        for key in (
            "recommendation",
            "recommended",
            "is_recommendation",
            "isRecommendation",
            "is_recommended",
            "isRecommended",
            "suggested",
            "is_suggested",
            "isSuggested",
            "promoted",
            "isPromoted",
            "is_promoted",
        )
    ) or bool(row.get("promotedMetadata") or row.get("promoted_metadata"))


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
            if SENSITIVE.search(k) or recommendation_tag(k) or is_recommendation(v):
                continue
            if k in RELATED:
                if isinstance(v, dict) and v.get("id"):
                    result[k] = {"id": str(v["id"])}
            else:
                result[k] = sanitize(v, True)
        return result
    if isinstance(value, list):
        return [sanitize(v, True) for v in value if not is_recommendation(v)]
    if isinstance(value, str) and value.startswith(("https://", "http://")):
        # Captions may begin with a URL immediately followed by punctuation
        # (including a full-width colon). Keep the normalized post text, but
        # never record an unparseable URL in the auxiliary evidence.
        try:
            url = urlsplit(value)
        except ValueError:
            return None
        if url.username or url.password:
            return None
        if SENSITIVE.search(url.query):
            return urlunsplit((url.scheme, url.netloc, url.path, "", ""))
    return value
