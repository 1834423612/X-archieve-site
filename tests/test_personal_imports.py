import io
import os
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from flask import Flask, g
from PIL import Image
from test_video import make_video

from worker import personal_imports as personal
from worker.database import connect

BASE = "/api/personal"
PROFILE = {"uid": "123", "handle": "sample", "name": "样例"}
POST = {"id": "987", "kind": "post", "text": "我的归档", "createdAt": "2020-02-02T03:00:00+03:00"}
MEDIA = BASE + "/media/123/987/"


def image_bytes(fmt="PNG", color="navy"):
    output = io.BytesIO()
    Image.new("RGB", (8, 6), color).save(output, format=fmt)
    return output.getvalue()


class PersonalImportTests(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.enterContext(patch.object(personal, "connect", return_value=nullcontext(self.db)))
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(personal, "ROOT", self.root))
        self.member, self.admin = self.db.execute(
            """INSERT INTO site_users(username,password_hash,role)
               VALUES ('import_test','-', 'user'),('import_admin','-', 'admin') RETURNING id,role"""
        ).fetchall()
        self.user = self.member
        app = Flask(__name__)
        app.testing = True
        app.register_blueprint(personal.imports)

        @app.before_request
        def authenticate():
            g.site_user = self.user

        self.client = app.test_client()

    def upload(self, entries, **options):
        return self.client.post(BASE + "/import", json={**PROFILE, "entries": entries, **options})

    def library(self, **args):
        result = self.client.get(BASE + "/library", query_string=args)
        self.assertEqual(result.status_code, 200, result.data)
        return result.json

    def test_separate_accounts_owners_and_kinds_even_for_admin(self):
        empty = {"accounts": [], "entries": [], "total": 0, "pageSize": 30}
        self.assertEqual(self.library(), empty)
        before = self.db.execute("SELECT count(*) AS n FROM posts").fetchone()
        self.assertEqual(self.upload([]).json, {"added": 0, "updated": 0})
        entries = [dict(POST, kind=k) for k in ("post", "like", "bookmark")]
        self.assertEqual(self.upload(entries + entries).json, {"added": 3, "updated": 0})
        self.assertEqual(self.upload(entries).json, {"added": 0, "updated": 0})
        self.assertEqual(
            self.upload([dict(POST, text="更新")], handle="renamed").json, {"added": 0, "updated": 1}
        )
        self.assertEqual(self.upload([POST], uid="555").json["added"], 1)
        page = self.library(uid="")
        self.assertEqual(page["accounts"], [dict(PROFILE, handle="renamed"), dict(PROFILE, uid="555")])
        self.assertEqual(
            page["entries"], [dict(POST, text="更新", createdAt="2020-02-02T00:00:00Z", media=[])]
        )
        self.assertEqual(self.library(uid="555")["entries"][0]["text"], POST["text"])
        for kind in ("like", "bookmark"):
            self.assertEqual(self.library(kind=kind)["entries"][0]["text"], POST["text"])
        self.user = self.admin
        self.assertEqual(self.library(uid="123"), empty)
        self.assertEqual(self.upload([dict(POST, text="admin")]).json["added"], 1)
        self.assertEqual(self.library()["entries"][0]["text"], "admin")
        self.user = self.member
        self.assertEqual(self.library()["entries"][0]["text"], "更新")
        self.assertEqual(self.db.execute("SELECT count(*) AS n FROM posts").fetchone(), before)

    def test_pagination_literal_search_and_no_auth(self):
        self.user = None
        self.assertEqual(self.client.get(BASE + "/library").status_code, 401)
        self.assertEqual(self.upload([POST]).status_code, 401)
        self.user = self.member
        entries = [dict(POST, id=str(i), createdAt=None) for i in range(1, 201)]
        entries[-1]["text"] = "100%_ABC"
        self.assertEqual(self.upload(entries).json["added"], 200)
        first = self.library()
        self.assertEqual((first["pageSize"], first["total"], len(first["entries"])), (30, 200, 30))
        self.assertEqual(first["entries"][0]["id"], "200")
        self.assertEqual(self.library(page=2)["entries"][0]["id"], "170")
        self.assertEqual(self.library(q="%_abc")["total"], 1)
        self.assertEqual(self.library(uid="999")["total"], 0)

    def test_invalid_batches_are_atomic(self):
        for bad in ({"uid": "01"}, {"uid": "../"}, {"handle": "@bad"}, {"name": ""}, {"owner_id": 123}):
            self.assertEqual(self.upload([], **bad).status_code, 400)
        for bad in (
            {"kind": "other"},
            {"kind": []},
            {"id": 4},
            {"id": "0"},
            {"id": "1/2"},
            {"createdAt": "no"},
            {"createdAt": "2021-10-31T10:00:00+02:99"},
            {"createdAt": False},
            {"text": "a\x00b"},
            {"media": []},
        ):
            self.assertEqual(self.upload([POST, dict(POST, **bad)]).status_code, 400, bad)
        self.assertEqual(self.upload([POST] * 201).status_code, 400)
        self.assertEqual(self.library()["accounts"], [])
        for query in ("uid=../", "kind=bad", "page=0", "page=1&page=2", "owner=2"):
            self.assertEqual(self.client.get(BASE + "/library?" + query).status_code, 400)

    def chunk(self, data, slot=0, offset=0, total=None, mime="application/octet-stream"):
        return self.client.post(
            MEDIA + str(slot),
            content_type=mime,
            data=data,
            query_string={"offset": offset, "total": total or len(data)},
        )

    def test_private_upload_is_sequential_and_readable_only_when_verified(self):
        data = image_bytes()
        self.upload([POST, dict(POST, kind="like")])
        self.assertEqual(self.chunk(data[4:], offset=4, total=len(data)).status_code, 409)
        self.assertEqual(self.chunk(data[:13], total=len(data)).json, {"complete": False})
        self.assertEqual(self.client.get(MEDIA + "0").status_code, 404)
        self.assertEqual(self.library()["entries"][0]["media"], [])
        self.assertEqual(self.chunk(data[12:], offset=12, total=len(data)).status_code, 409)
        self.assertEqual(self.chunk(data[13:], offset=13, total=len(data) + 1).status_code, 409)
        self.assertEqual(self.chunk(data[13:], offset=13, total=len(data)).json, {"complete": True})
        self.assertEqual(self.library()["entries"][0]["media"], [{"kind": "image", "url": MEDIA + "0"}])
        self.assertEqual(self.library(kind="like")["entries"][0]["media"], [])
        with self.client.get(MEDIA + "0") as response:
            self.assertEqual(response.data, data)
            self.assertEqual(response.content_type, "image/png")
            self.assertIn("no-store", response.headers["Cache-Control"])
            self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.user = self.admin
        self.assertEqual(self.client.get(MEDIA + "0").status_code, 404)
        self.assertEqual(self.chunk(data).status_code, 404)
        self.upload([dict(POST, kind="like")])
        self.assertEqual(self.chunk(data).status_code, 404)
        self.upload([POST])
        replacement = image_bytes(color="orange")
        self.assertEqual(self.chunk(replacement).json, {"complete": True})
        with self.client.get(MEDIA + "0") as response:
            self.assertEqual(response.data, replacement)
        self.user = self.member
        with self.client.get(MEDIA + "0") as response:
            self.assertEqual(response.data, data)

    def test_video_ranges_image_formats_and_sorted_slots(self):
        self.upload([POST])
        video = make_video()
        self.assertEqual(self.chunk(video, slot=2).json, {"complete": True})
        for slot, fmt in ((3, "WEBP"), (0, "JPEG"), (1, "GIF")):
            data = image_bytes(fmt)
            self.assertEqual(self.chunk(data, slot=slot).json, {"complete": True})
            with self.client.get(MEDIA + str(slot)) as response:
                self.assertEqual(response.content_type, "image/" + fmt.lower())
                self.assertEqual(response.data, data)
        media = self.library()["entries"][0]["media"]
        self.assertEqual(
            media, [{"kind": "video" if i == 2 else "image", "url": MEDIA + str(i)} for i in range(4)]
        )
        url = MEDIA + "2"
        with self.client.get(url, headers={"Range": "bytes=4-11"}) as response:
            self.assertEqual(response.status_code, 206)
            self.assertEqual(response.headers["Content-Range"], f"bytes 4-11/{len(video)}")
            self.assertEqual(response.content_type, "video/mp4")
            self.assertEqual(response.data, video[4:12])
        with self.client.head(url) as head:
            self.assertEqual(head.content_length, len(video))
            self.assertFalse(head.data)
        self.assertEqual(self.client.get(url, headers={"Range": "bytes=9999999-"}).status_code, 416)

    def test_spoofed_files_and_invalid_replacement_never_publish(self):
        self.upload([POST])
        original = image_bytes()
        self.assertEqual(self.chunk(original).json, {"complete": True})
        for data in (b"<svg onload='alert(1)'/>", b"\x00\x00\x00\x18ftypisom", original[:30]):
            self.assertEqual(self.chunk(data).status_code, 400)
        with self.client.get(MEDIA + "0") as response:
            self.assertEqual(response.data, original)
        self.assertEqual(self.chunk(image_bytes("JPEG")).json, {"complete": True})
        self.assertEqual(sum(f.is_file() for f in self.root.rglob("*")), 1)
        self.assertEqual(self.chunk(original, slot=4).status_code, 400)
        self.assertEqual(self.chunk(original, mime="image/png").status_code, 415)
        self.assertEqual(self.chunk(b"").status_code, 400)
        self.assertEqual(self.chunk(b"x" * (4 * 1024 * 1024 + 1)).status_code, 413)
        self.assertEqual(self.chunk(b"x", total=513 * 1024 * 1024).status_code, 413)
        self.assertEqual(self.client.get(BASE + "/media/../987/0").status_code, 400)
        self.user = None
        self.assertEqual(self.client.get(MEDIA + "0").status_code, 401)

    def test_media_quota_includes_pending_uploads_and_is_per_member(self):
        data = image_bytes()
        self.upload([POST])
        with patch.object(personal, "MAX_USER_BYTES", len(data)):
            self.assertEqual(self.chunk(data[:12], total=len(data)).json, {"complete": False})
            self.assertEqual(self.chunk(data, slot=1).status_code, 413)
            self.assertEqual(self.chunk(data[12:], offset=12, total=len(data)).json, {"complete": True})
            self.assertEqual(self.chunk(data, slot=1).status_code, 413)
            self.user = self.admin
            self.upload([POST])
            self.assertEqual(self.chunk(data).json, {"complete": True})

    def test_untrusted_storage_path_and_interrupted_replacement(self):
        original, replacement = image_bytes(), image_bytes("JPEG")
        self.upload([POST])
        self.assertEqual(self.chunk(original).json, {"complete": True})
        self.assertEqual(self.chunk(replacement[:15], total=len(replacement)).json, {"complete": False})
        with self.client.get(MEDIA + "0") as response:
            self.assertEqual(response.data, original)
        folder = self.root / ".state" / "site-imports" / str(self.member["id"])
        target = self.root / "elsewhere"
        target.write_bytes(b"private")
        part = next(folder.glob("*.part"))
        part.unlink()
        part.symlink_to(target)
        self.assertEqual(self.chunk(replacement).status_code, 409)
        self.assertEqual(target.read_bytes(), b"private")
        with self.client.get(MEDIA + "0") as response:
            self.assertEqual(response.data, original)

    def test_application_requires_authenticated_same_origin_uploads(self):
        from worker import api

        self.client = api.app.test_client()
        env = {"ARCHIVE_REQUIRE_LOGIN": "1", "ARCHIVE_PASSWORD": "", "ARCHIVE_API_SOCKET": ""}
        with patch.dict(os.environ, env), patch.object(api.site_auth, "current_user") as login:
            login.return_value = None
            self.assertEqual(self.upload([POST]).status_code, 401)
            self.assertEqual(self.chunk(image_bytes()).status_code, 401)
            login.return_value = self.member
            self.assertEqual(self.upload([POST]).json["added"], 1)
            self.assertEqual(self.chunk(image_bytes()).json, {"complete": True})
            self.client.environ_base["HTTP_SEC_FETCH_SITE"] = "cross-site"
            self.assertEqual(self.chunk(image_bytes()).status_code, 403)
            self.assertEqual(self.upload([]).status_code, 403)
