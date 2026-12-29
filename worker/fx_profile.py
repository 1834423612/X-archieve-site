"""Allowlisted FxEmbed v2 profile evidence and its smaller reader projection."""

import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

from .evidence import is_recommendation, sanitize

COUNTS = ("followers", "following", "statuses", "media_count", "likes")
READER_KEYS = (
    *COUNTS,
    "location",
    "website",
    "joined",
    "verification",
    "about_account",
    "profession",
    "profile_embed",
    "birthday",
)

# A private session can observe the same UID as an earlier public capture.
# Older snapshots predate private_profile, so check the endpoint as well.
VISIBLE_PROFILE = """(
        site_reader.viewer() IS NULL OR EXISTS (
            SELECT FROM xarchive.site_users v WHERE v.id=site_reader.viewer()
                AND (v.role='admin' OR v.can_view_protected))
        OR (NOT s.private_profile AND r.endpoint_name NOT IN ('fxembed-session','fxembed-session-profile'))
    )"""

VISIBLE_BIO = f"""SELECT s.biography, s.raw_profile, s.response_id
    FROM xarchive.user_snapshots s JOIN xarchive.raw_responses r USING(response_id)
    WHERE s.user_id=a.id AND s.biography IS NOT NULL AND {VISIBLE_PROFILE}
    ORDER BY s.snapshot_id DESC LIMIT 1"""

VISIBLE_NAME = f"""SELECT s.display_name
    FROM xarchive.user_snapshots s JOIN xarchive.raw_responses r USING(response_id)
    WHERE s.user_id=a.id AND s.display_name IS NOT NULL AND {VISIBLE_PROFILE}
    ORDER BY s.snapshot_id DESC LIMIT 1"""


def _text(value, limit=1024):
    return (
        isinstance(value, str)
        and len(value) <= limit
        and not re.search(r"[\x00\ud800-\udfff]", value)
    )


def _number(value):
    return type(value) is int and 0 <= value < 2**63


def _url(value):
    if not _text(value, 4096) or re.search(r"[\s\\\x00-\x1f\x7f]", value):
        return None
    try:
        url = urlsplit(value)
        if url.scheme in ("https", "http") and url.hostname and url.username is None:
            _ = url.port  # Reject invalid port numbers too.
            return sanitize(value)
    except ValueError:
        pass
    return None


def joined_at(value):
    """X supplies a legacy RFC date in joined. Never substitute archive time."""
    if not _text(value, 100) or not value:
        return None
    try:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            parsed = parsedate_to_datetime(value)
        return parsed.astimezone(UTC) if parsed.tzinfo else None
    except (ValueError, TypeError, OverflowError):
        return None


def _profession(user):
    for key in ("profession", "occupation", "professional_category"):
        if _text(user.get(key), 200) and user[key].strip():
            return user[key].strip()
    professional = user.get("professional")
    categories = (
        professional.get("category") if isinstance(professional, dict) else None
    )
    if isinstance(categories, list):
        for category in categories[:10]:
            if (
                isinstance(category, dict)
                and _text(category.get("name"), 200)
                and category["name"].strip()
            ):
                return category["name"].strip()
    return None


def _about(value):
    result = {}
    for key in ("based_in", "source"):
        if key in value and (value[key] is None or _text(value[key])):
            result[key] = value[key]
    for key in ("location_accurate", "created_country_accurate"):
        if isinstance(value.get(key), bool) or (key in value and value[key] is None):
            result[key] = value[key]
    changes = value.get("username_changes")
    if isinstance(changes, dict) and _number(changes.get("count")):
        result["username_changes"] = {"count": changes["count"]}
        if (
            _text(changes.get("last_changed_at"), 100)
            or changes.get("last_changed_at") is None
        ):
            result["username_changes"]["last_changed_at"] = changes.get(
                "last_changed_at"
            )
    return result


def _description(value):
    # Do not copy arbitrary nested response data, related accounts or credentials.
    if not _text(value.get("text"), 10000):
        return None
    result = {"text": value["text"], "facets": []}
    length = len(value["text"].encode("utf-16-le")) // 2
    if isinstance(value.get("facets"), list):
        for facet in value["facets"][:256]:
            if not isinstance(facet, dict) or is_recommendation(facet):
                continue
            indices = facet.get("indices")
            if (
                isinstance(indices, list)
                and len(indices) == 2
                and all(map(_number, indices))
                and 0 <= indices[0] < indices[1] <= length
                and _text(facet.get("type"), 64)
            ):
                fields = {
                    k: facet[k]
                    for k in ("type", "original", "replacement", "display", "id")
                    if _text(facet.get(k), 4096)
                }
                if fields["type"] == "url":
                    replacement = _url(fields.get("replacement") or fields.get("original"))
                    if not replacement:
                        continue
                    fields["replacement"] = replacement
                result["facets"].append({"indices": indices, **sanitize(fields)})
    return result


def biography(user):
    """Some sparse profiles supply only the unexpanded text with its UTF-16 facets."""
    raw = user.get("raw_description")
    if user.get("description") is None and isinstance(raw, dict) and _text(raw.get("text"), 10000):
        return raw["text"]
    return user.get("description")


def snapshot_profile(user, uid, *, attribution_only=False):
    """Project only the verified subject, never a wrapper's quoted author."""
    if not isinstance(user, dict) or user.get("id") != uid or is_recommendation(user):
        return {}
    result = {}
    verification = user.get("verification")
    if isinstance(verification, dict) and isinstance(
        verification.get("verified"), bool
    ):
        badge = {"verified": verification["verified"]}
        if verification.get("type") in (
            "individual",
            "organization",
            "government",
            None,
        ):
            badge["type"] = verification.get("type")
        if not attribution_only:
            for key in ("verified_at", "verified_by"):
                if key in verification and (
                    _text(verification[key]) or verification[key] is None
                ):
                    badge[key] = verification[key]
            if isinstance(verification.get("identity_verified"), bool):
                badge["identity_verified"] = verification["identity_verified"]
        result["verification"] = badge
    if attribution_only:
        return {"id": uid, **result} if result else {}
    for key in (
        "type",
        "id",
        "screen_name",
        "name",
        "description",
        "location",
        "joined",
    ):
        if _text(user.get(key), 10000 if key == "description" else 1024):
            result[key] = user[key]
    for key in ("avatar_url", "banner_url", "url"):
        if key in user and (user[key] is None or _url(user[key])):
            result[key] = _url(user[key])
    for key in ("protected", "profile_embed"):
        if isinstance(user.get(key), bool):
            result[key] = user[key]
    for key in COUNTS:
        if _number(user.get(key)):
            result[key] = user[key]
    website = user.get("website")
    if isinstance(website, dict) and (url := _url(website.get("url"))):
        result["website"] = {"url": url}
        if _text(website.get("display_url"), 4096):
            result["website"]["display_url"] = website["display_url"]
    elif "website" in user and website is None:
        result["website"] = None
    if isinstance(user.get("about_account"), dict) and (
        about := _about(user["about_account"])
    ):
        result["about_account"] = about
    if profession := _profession(user):
        result["profession"] = profession
    birthday = user.get("birthday")
    if isinstance(birthday, dict):
        parts = {
            k: birthday[k] for k, limit in (("day", 31), ("month", 12), ("year", 9999))
            if _number(birthday.get(k)) and 1 <= birthday[k] <= limit
        }
        if parts:
            result["birthday"] = parts
    if isinstance(user.get("raw_description"), dict):
        result["raw_description"] = _description(user["raw_description"])
    return result


def projection(snapshot):
    fields = {
        key: snapshot[key]
        for key in READER_KEYS
        if key in snapshot and snapshot[key] != ""
    }
    if "joined" in fields:
        joined = joined_at(fields.pop("joined"))
        if joined:
            fields["joined"] = joined.isoformat()
    url = snapshot.get("url")
    if isinstance(url, str) and (match := re.fullmatch(
        r"https://(?:www\.)?(?:x|twitter)\.com/([A-Za-z0-9_]{1,15})/?", url, re.IGNORECASE | re.ASCII
    )) and match[1].lower() == str(snapshot.get("screen_name", "")).lower():
        fields["url"] = url
    return fields


def reader_profile(user):
    return projection(snapshot_profile(user, user["id"]))


def enrich_account(account):
    """Use the bio's own facets, never stale links from an earlier profile."""
    raw = snapshot_profile(account.pop("_snapshot"), account["id"])
    account["bio"] = account.pop("_biography")
    if not raw:
        return account
    fields = {**projection(raw), **(account.get("profile") or {})}
    description = raw.get("raw_description")
    if description and description["facets"] and biography(raw) == account["bio"]:
        fields["raw_description"] = description
    account["profile"] = fields or None
    return account
