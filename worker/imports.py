"""Import the kit's gallery-dl output and X's own collection export, without executing JS."""

import json
import re
from datetime import datetime, timezone
from html.parser import HTMLParser

from .ingest import guard, identifier, ingest_page, queue
from .media import publish_file


def gallery_author(row):
    return {
        "id": identifier(str(row["id"])),
        "handle": row.get("name"),
        "name": row.get("nick"),
        "bio": row.get("description"),
    }


def gallery_date(value):
    if not value:
        return None
    parsed = datetime.fromisoformat(value)
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).isoformat()


def load_sidecar(path, root):
    if not path.resolve().is_relative_to(root):
        raise ValueError("Sidecar outside import directory")
    return json.loads(path.read_text(encoding="utf-8-sig"))


class ArticleText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "template", "head"):
            self.hidden += 1
        elif not self.hidden and tag in ("p", "br", "li", "h1", "h2", "h3", "div"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "template", "head"):
            self.hidden = max(0, self.hidden - 1)
        elif not self.hidden and tag in ("p", "li", "h1", "h2", "h3", "div"):
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)

    def text(self):
        return "\n".join(line.strip() for line in "".join(self.parts).splitlines() if line.strip())


def import_gallery(db, directory):
    root = directory.resolve(strict=True)
    saved = skipped = missing = 0
    for path in sorted(root.rglob("*.post.json")):
        meta = load_sidecar(path, root)
        wrapper = identifier(str(meta["tweet_id"]))
        original = meta.get("retweet_id")
        repost = bool(original and str(original) != "0" and str(original) != wrapper)
        pid = identifier(str(original)) if repost else wrapper
        guard(db)
        if db.execute("SELECT 1 FROM exclusions WHERE post_id=%s", (pid,)).fetchone():
            skipped += 1
            continue
        stem = path.name.removesuffix(".post.json")
        if not re.fullmatch(r"\d+_\d+", stem):
            raise ValueError(f"Unexpected gallery post filename: {path.name}")
        count = int(meta.get("count") or 0)
        if not 0 <= count <= 100:
            raise ValueError("Invalid gallery attachment count")
        by_num = {}
        documents = set()
        article_text = None
        for side in path.parent.glob(stem + "_*.media.json"):
            m = load_sidecar(side, root)
            n = int(m["num"])
            if not 1 <= n <= 100 or side.name != f"{stem}_{n}.media.json":
                raise ValueError("Invalid gallery attachment index")
            ext = m.get("extension") or ""
            if not re.fullmatch("[a-zA-Z0-9]{1,8}", ext):
                raise ValueError("Invalid media extension")
            local = side.with_name(f"{stem}_{n}.{ext}").resolve()
            if not local.is_relative_to(root):
                raise ValueError("Attachment outside import directory")
            if ext.lower() in ("html", "htm") and str(m.get("type", "")).startswith("article"):
                documents.add(n)
                if local.is_file():
                    if local.stat().st_size > 8 * 1024 * 1024:
                        raise ValueError("Article document too large")
                    parsed = ArticleText()
                    parsed.feed(local.read_text(encoding="utf-8-sig"))
                    parsed.close()
                    article_text = parsed.text()
                else:
                    missing += 1
                continue
            kind = (
                "video"
                if ext.lower() in ("mp4", "webm", "mov") or m.get("type") in ("video", "animated_gif")
                else "image"
            )
            by_num[n] = ({"kind": kind, "alt": m.get("description"), "url": None}, local)
        attachments = [
            by_num.get(n, ({"kind": "image", "url": None}, None))
            for n in range(1, max(count, max(by_num, default=0)) + 1)
            if n not in documents
        ]
        p = {
            "id": pid,
            "text": meta.get("content"),
            "author": gallery_author(meta.get("author") or meta["user"]),
            "createdAt": gallery_date(meta.get("date_original") if repost else meta.get("date")),
            "article": article_text,
            "media": [m for m, _ in attachments],
        }
        if meta.get("reply_id") and str(meta["reply_id"]) != "0":
            p.update(replyTo=str(meta["reply_id"]), kind="reply")
        if repost:
            p.update(
                kind="repost",
                owner=gallery_author(meta["user"]),
                eventId=wrapper,
                eventAt=gallery_date(meta.get("date")),
            )
        ingest_page(db, {"posts": [p]}, "gallery-dl")
        if meta.get("quote_id") and str(meta["quote_id"]) != "0":
            parent = identifier(str(meta["quote_id"]))
            if (
                parent != pid
                and not db.execute("SELECT 1 FROM exclusions WHERE post_id=%s", (parent,)).fetchone()
            ):
                db.execute("INSERT INTO posts(post_id) VALUES (%s) ON CONFLICT DO NOTHING", (parent,))
                db.execute(
                    """INSERT INTO post_relations SELECT %s,%s,'quote_of',response_id,now() FROM captured_items
                            WHERE post_id=%s ORDER BY response_id DESC LIMIT 1 ON CONFLICT DO NOTHING""",
                    (parent, pid, pid),
                )
        for i, (_, local) in enumerate(attachments):
            if not local or not local.is_file():
                missing += 1
                continue
            vid = db.execute(
                """SELECT variant_id FROM posts p JOIN media_slots s ON s.post_version_id=p.selected_version_id
                           JOIN media_variants USING(slot_id) WHERE p.post_id=%s AND s.slot_index=%s AND s.role='attachment'""",
                (pid, i),
            ).fetchone()
            if vid:
                publish_file(db, vid["variant_id"], local)
        saved += 1
    if not (saved or skipped):
        raise ValueError("No kit .post.json files in this directory")
    return {"saved": saved, "excluded": skipped, "missingFiles": missing}


def import_collection(db, path, enrich=False):
    return import_collection_text(db, path.read_text(encoding="utf-8-sig"), enrich)


def import_collection_text(db, text, enrich=False):
    text = text.lstrip("\ufeff").strip()
    text = re.sub(r"^window\.YTD\.(?:like|likes|bookmark|bookmarks)\.part[0-9]+\s*=\s*", "", text)
    items = json.loads(text.removesuffix(";").strip())
    if not isinstance(items, list):
        raise ValueError("Expected an X likes or bookmarks export")
    saved = skipped = 0
    for wrapper in items:
        key = next(
            (
                k
                for k in ("like", "bookmark")
                if isinstance(wrapper, dict) and isinstance(wrapper.get(k), dict)
            ),
            None,
        )
        if not key:
            raise ValueError("Unsupported collection record")
        row = wrapper[key]
        pid = identifier(str(row.get("tweetId") or row.get("id")))
        mark = "liked" if key == "like" else "bookmarked"
        result = ingest_page(
            db,
            {
                "posts": [
                    {
                        "id": pid,
                        "author": None,
                        "text": row.get("fullText"),
                        "complete": False,
                        mark: True,
                    }
                ]
            },
            "x-export",
        )
        saved += result["saved"]
        skipped += result["excluded"]
        if result["saved"]:
            db.execute(f"UPDATE marks SET {mark}=true WHERE post_id=%s", (pid,))
            if enrich and not db.execute(
                "SELECT 1 FROM remote_posts WHERE post_id=%s AND resolved_at IS NULL", (pid,)
            ).fetchone():
                queue(db, "status", "enrich:" + pid, {"id": pid, "source": "fxembed", "mark": mark})
    return {"saved": saved, "excluded": skipped}
