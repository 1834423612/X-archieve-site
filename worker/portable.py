"""Create a private reading copy with a local browser viewer and verified media."""

import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import zipfile

from . import reader
from .database import ROOT
from .ingest import guard
from .media import CHUNK, open_object, readable

ASSETS = ROOT / "web" / "offline"
EXTENSIONS = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "image/gif": "gif",
    "image/avif": "avif",
    "video/mp4": "mp4",
    "video/webm": "webm",
    "video/quicktime": "mov",
}


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def write_data(archive, spool, title):
    spool.seek(0)
    with archive.open("events.jsonl", "w", force_zip64=True) as out:
        shutil.copyfileobj(spool, out, CHUNK)
    spool.seek(0)
    with archive.open("data.js", "w", force_zip64=True) as out:
        out.write(b"window.archiveTitle=" + json_bytes(title) + b";\nwindow.archiveEvents=[\n")
        for i, line in enumerate(spool):
            if i:
                out.write(b",")
            out.write(line.replace(b"<", b"\\u003c").replace(b">", b"\\u003e").replace(b"&", b"\\u0026"))
        out.write(b"];\n")


class ArchivedMedia:
    def __init__(self, db, archive):
        self.db = db
        self.archive = archive
        self.variants = {}
        self.files = {}

    def local_path(self, url):
        if url is None or url in self.variants:
            return self.variants.get(url)
        match = re.fullmatch(r"/api/media/([0-9]+)", url)
        if not match:
            raise ValueError("Unexpected external media reference")
        row = readable(self.db, int(match[1]))
        if row is None:
            raise ValueError("Archived media disappeared during export")
        sha = row["object_sha256"]
        ext = EXTENSIONS.get(row["content_type"], "bin")
        name = f"objects/{sha}.{ext}"
        if name not in self.files:
            size = 0
            checksum = hashlib.sha256()
            with (
                contextlib.closing(open_object(row)) as src,
                self.archive.open(name, "w", force_zip64=True) as out,
            ):
                for chunk in iter(lambda: src.read(CHUNK), b""):
                    out.write(chunk)
                    checksum.update(chunk)
                    size += len(chunk)
            if size != row["size_bytes"] or checksum.hexdigest() != sha:
                raise ValueError("Stored media failed reading-copy verification")
            self.files[name] = sha
        self.variants[url] = name
        return name


def export_reader(db, path, account=None, *, record_member=None):
    """Stream a timeline. Job callers record actual members and check exclusions before publication."""
    if path.exists():
        raise FileExistsError(path)
    css = subprocess.run(
        ["node", "scripts/reader-css.mjs"], cwd=ROOT / "web", stdout=subprocess.PIPE, check=True
    ).stdout
    if record_member is None:
        guard(db)
    profile = reader.accounts(db, account.lstrip("@")) if account else None
    if account and profile is None:
        raise ValueError("Unknown archive account")
    title = (profile["name"] + " · 离线归档") if profile else "离线归档"
    where = " WHERE e.owner_user_id=%s" if profile else ""
    args = (profile["id"],) if profile else ()
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".reading-", suffix=".tmp") as temp:
        with (
            zipfile.ZipFile(temp, "w", allowZip64=True) as archive,
            tempfile.TemporaryFile(dir=path.parent) as spool,
        ):
            media = ArchivedMedia(db, archive)
            count = missing = 0
            with db.cursor(name="reading_events") as cursor:
                cursor.execute(reader.POST_SELECT + where + reader.ORDER, args)
                for post in cursor:
                    reader.iso(post)
                    post["author"]["avatar"] = media.local_path(post["author"]["avatar"])
                    for choice in (post.get("poll") or {}).get("choices", []):
                        if choice.pop("imageMedia", None):
                            choice["image"] = media.local_path(choice.get("image"))
                            if not choice["image"]:
                                missing += 1
                    for attachment in post["media"]:
                        attachment["url"] = media.local_path(attachment["url"])
                        if not attachment["url"]:
                            missing += 1
                    if record_member is not None:
                        record_member(post["id"])
                    spool.write(json_bytes(post) + b"\n")
                    count += 1
            write_data(archive, spool, title)
            archive.write(ASSETS / "index.html", "index.html")
            archive.write(ASSETS / "reader.js", "reader.js")
            archive.write(ROOT / "web/public/licenses/TweetNook-2.0.txt", "licenses/TweetNook-2.0.txt")
            archive.write(ROOT / "web/TWEETNOOK-NOTICE.md", "licenses/NOTICE.md")
            archive.writestr("reader.css", css)
            archive.writestr(
                "README.txt",
                "将整个 ZIP 解压到同一目录，双击 index.html。搜索、文章、图片及已归档的视频均在本地打开。\n"
                "events.jsonl 保存按事件排序的阅读数据。manifest.json 含每个文件的 SHA-256 校验值。\n",
            )
            files = dict(media.files)
            for name in archive.namelist():
                if name not in files:
                    with archive.open(name) as src:
                        files[name] = hashlib.file_digest(src, "sha256").hexdigest()
            manifest = {
                "format": "xarchive-reader-v1",
                "account": profile["id"] if profile else None,
                "events": count,
                "objects": len(media.files),
                "missingAttachments": missing,
                "files": files,
            }
            archive.writestr("manifest.json", json_bytes(manifest))
        temp.flush()
        os.fsync(temp.fileno())
        os.link(temp.name, path)
    return {k: manifest[k] for k in ("events", "objects", "missingAttachments")}


def verify_reader(path):
    with zipfile.ZipFile(path) as archive:
        members = archive.namelist()
        manifest = json.loads(archive.read("manifest.json"))
        if (
            manifest.get("format") != "xarchive-reader-v1"
            or len(set(members)) != len(members)
            or set(members) != set(manifest["files"]) | {"manifest.json"}
            or not {"index.html", "reader.js", "events.jsonl", "data.js", "reader.css"}.issubset(members)
        ):
            raise ValueError("Invalid reading-copy manifest")
        for name, expected in manifest["files"].items():
            with archive.open(name) as member:
                if hashlib.file_digest(member, "sha256").hexdigest() != expected:
                    raise ValueError("Reading-copy checksum mismatch: " + name)
    return {"verifiedFiles": len(manifest["files"]), "events": manifest["events"]}
