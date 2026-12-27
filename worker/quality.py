"""Choose the best representation actually advertised for a single attachment."""

import re
from urllib.parse import parse_qsl, urlencode, urlsplit

from .media import validated_url


def positive(value):
    if isinstance(value, int) and not isinstance(value, bool):
        return max(0, value)
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,12}", value):
        return int(value)
    return 0


def original_photo(url):
    if not url:
        return url
    parts = urlsplit(url)
    if parts.hostname != "pbs.twimg.com" or not parts.path.startswith("/media/"):
        return url
    # Older responses may use the path suffix instead of ?name=small.
    path = re.sub(r":(?:thumb|small|medium|large|orig|[0-9]+x[0-9]+)$", "", parts.path)
    params = [
        (key, val)
        for key, val in parse_qsl(parts.query, keep_blank_values=True)
        if key.lower() != "name"
    ]
    return parts._replace(path=path, query=urlencode([*params, ("name", "orig")])).geturl()


def original_profile(url):
    if not url:
        return url
    parts = urlsplit(url)
    if parts.hostname != "pbs.twimg.com":
        return url
    if parts.path.startswith("/profile_images/"):
        path = re.sub(r"_(?:normal|bigger|mini|[0-9]+x[0-9]+)(?=\.[a-zA-Z0-9]+$)", "", parts.path)
    elif parts.path.startswith("/profile_banners/"):
        path = re.sub(r"/(?:web|mobile|ipad|[0-9]+x[0-9]+)(?:_retina)?$", "", parts.path)
    else:
        return url
    return parts._replace(path=path).geturl()


def pixels(variant, path):
    value = positive(variant.get("width")) * positive(variant.get("height"))
    if value:
        return value
    for text in [variant.get("resolution"), path]:
        if isinstance(text, str) and (
            match := re.search(r"(?:^|/)([0-9]{2,5})x([0-9]{2,5})(?:/|$)", text)
        ):
            return int(match[1]) * int(match[2])
    return 0


def best_video(media, paid):
    """Prefer resolution, then bitrate and progressive delivery on ties.

    An HLS master with no dimensions is a fallback, not evidence that its
    streams beat the best known MP4. The HLS downloader ranks its renditions.
    """
    variants = [*((media.get("video_info") or {}).get("variants") or []), *(media.get("formats") or [])]
    if not paid and media.get("url"):
        variants.append({"url": media["url"]})
    choices = []
    for variant in variants:
        if not isinstance(variant, dict) or not isinstance(variant.get("url"), str):
            continue
        address = variant["url"]
        try:
            path = validated_url(address).path.lower()
        except ValueError:
            continue
        mime = (
            str(
                variant.get("container")
                or variant.get("content_type")
                or variant.get("contentType")
                or ""
            )
            .split(";")[0]
            .strip()
            .lower()
        )
        mp4 = mime in {"mp4", "video/mp4"} or path.endswith(".mp4")
        hls = mime in {
            "m3u8",
            "application/x-mpegurl",
            "application/vnd.apple.mpegurl",
        } or path.endswith(".m3u8")
        if not (mp4 or hls):
            continue
        bitrate = positive(variant.get("bitrate")) or positive(variant.get("bit_rate"))
        choices.append(((pixels(variant, path), bitrate, mp4), address))
    if not choices:
        return None if paid else media.get("url")
    return max(choices, key=lambda pair: pair[0])[1]
