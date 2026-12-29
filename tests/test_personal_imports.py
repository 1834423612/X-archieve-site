from concurrent.futures import ThreadPoolExecutor
import io
import hashlib
import json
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

    def checkpoint(self, batches=None, **kw):
        return self.client.post(BASE + "/import/progress", json={
            **PROFILE, "batches": batches or [], "media": [{"post": "987", "slot": 0}], **kw,
        })

    def send_part(self, data, index, **override):
        width = personal.MAX_CHUNK
        chunks = [data[i:i + width] for i in range(0, len(data), width)]
        parts = [hashlib.sha256(chunk).hexdigest() for chunk in chunks]
        key = hashlib.sha256("".join(parts).encode()).hexdigest()
        return self.client.post(MEDIA + "0", data=chunks[index], content_type="application/octet-stream",
                                query_string={"offset": index * width, "total": len(data),
                                              "upload": key, "part": parts[index], **override})

    def test_resume_text_matches_exact_batch_and_current_account(self):
        raw = json.dumps({**PROFILE, "entries": [POST, dict(POST, id="12")]}).encode()
        digest = hashlib.sha256(raw).hexdigest()
        self.assertEqual(self.checkpoint([digest]).json, {"batches": [], "media": []})
        self.assertEqual(self.client.post(BASE + "/import", data=raw, content_type="application/json").json,
                         {"added": 2, "updated": 0})
        self.assertEqual(self.checkpoint([digest]).json["batches"], [digest])
        self.assertFalse(self.checkpoint([digest], name="renamed").json["batches"])
        self.user = self.admin
        self.assertFalse(self.checkpoint([digest]).json["batches"])
        self.user = self.member
        self.assertEqual(self.upload([dict(POST, text="new")]).json["updated"], 1)
        self.assertFalse(self.checkpoint([digest]).json["batches"])
        for extra in ({"owner_id": 1}, {"media": [{}]}, {"media": [{"post": "1", "slot": True}]},
                      {"batches": [digest] * 201}, {"batches": ["x"]}):
            self.assertEqual(self.checkpoint(**extra).status_code, 400)
        self.user = None
        self.assertEqual(self.checkpoint([digest]).status_code, 401)

    def test_resume_out_of_order_duplicate_and_last_ack_lost(self):
        self.upload([POST])
        data = image_bytes()
        with patch.object(personal, "MAX_CHUNK", 32):
            self.assertEqual(self.send_part(data, 2).json, {"complete": False})
            self.assertEqual(self.send_part(data, 0).json, {"complete": False})
            self.assertEqual(self.send_part(data, 0).json, {"complete": False})
            self.assertEqual(self.checkpoint().json["media"][0]["received"], [0, 2])
            self.user = self.admin
            self.assertFalse(self.checkpoint().json["media"])
            self.user = self.member
            self.assertEqual(self.client.get(MEDIA + "0").status_code, 404)
            self.assertEqual(self.send_part(data, 1).json, {"complete": True})
            self.assertEqual(self.send_part(data, 1).json, {"complete": True})
            self.assertTrue(self.checkpoint().json["media"][0]["complete"])
            with self.client.get(MEDIA + "0") as res:
                self.assertEqual(res.data, data)
            self.assertEqual(len([p for p in self.root.rglob("*") if p.is_file()]), 1)

    def test_visible_checkpoint_after_reload_is_private_and_counts_real_files(self):
        import zlib
        status = BASE + "/import/checkpoint"
        done = BASE + "/import/complete"
        self.assertEqual(self.client.get(status).json, {"resume": None})
        data = image_bytes()
        self.upload([POST])
        self.assertEqual(self.send_part(data, 0).json, {"complete": True})
        self.assertEqual(self.send_part(data, 0).json, {"complete": True})
        media = self.checkpoint().json["media"][0]
        self.assertEqual(media['size'], len(data))
        self.assertEqual(media['crc32'], f"{zlib.crc32(data):08x}")
        self.assertEqual(self.client.post(done, json={"uid":"123"}).status_code, 200)
        receipt = self.client.get(status).json["resume"]
        self.assertTrue(receipt["completed"])
        with patch.object(personal, "MAX_CHUNK", 32):
            self.send_part(image_bytes(color="pink"), 1)
        receipt = self.client.get(status).json["resume"]
        self.assertEqual((receipt["records"], receipt["files"], receipt["bytes"], receipt["partialBytes"]),
                         (1, 1, len(data), 32))
        self.assertFalse(receipt["completed"])
        # A text-only confirmation cannot hide a paused media replacement.
        self.assertEqual(self.client.post(done, json={"uid": "123"}).status_code, 200)
        self.assertFalse(self.client.get(status).json["resume"]["completed"])
        self.user = self.admin
        self.assertEqual(self.client.get(status).json, {"resume": None})
        self.assertEqual(self.client.post(done, json={"uid":"123"}).status_code, 404)
        self.assertEqual(self.client.get(status+"?owner=1").status_code, 400)

    def test_quick_file_invalid_payload_or_quota_keeps_old_version(self):
        self.upload([POST])
        data = image_bytes()
        self.send_part(data, 0)
        self.assertEqual(self.send_part(data, 0, upload="c"*64).status_code, 400)
        self.assertEqual(self.send_part(b"not an image", 0).status_code, 400)
        with patch.object(personal, "MAX_USER_BYTES", len(data)):
            self.assertEqual(self.send_part(image_bytes("JPEG"), 0).status_code, 413)
        with self.client.get(MEDIA+"0") as res:
            self.assertEqual(res.data, data)
        self.assertEqual(len([p for p in self.root.rglob("*") if p.is_file()]), 1)

    def test_resume_rejects_wrong_hash_and_preserves_old_object(self):
        self.upload([POST])
        data = image_bytes()
        self.chunk(data)
        other = image_bytes(color="pink")
        with patch.object(personal, "MAX_CHUNK", 32):
            for args in ({"part": "0"*64}, {"upload": "oops"}, {"offset": 1}):
                self.assertEqual(self.send_part(other, 0, **args).status_code, 400)
            for i in [0, 1, 2]:
                res = self.send_part(other, i, upload="0"*64)
            self.assertEqual(res.status_code, 400)
            self.send_part(other, 1)
            self.send_part(data, 2)
            self.assertEqual(self.checkpoint().json["media"][0]["received"], [2])
            with self.client.get(MEDIA + "0") as res:
                self.assertEqual(res.data, data)
            self.assertEqual(self.chunk(other[32:64], offset=32, total=len(data)).status_code, 409)

    def test_resume_missing_file_recovers_and_counts_quota_only_once(self):
        self.upload([POST])
        data = image_bytes()
        with patch.object(personal, "MAX_CHUNK", 32), patch.object(personal, "MAX_USER_BYTES", len(data)):
            self.send_part(data, 0)
            self.assertEqual(self.chunk(b"x", slot=1).status_code, 413)
            next(self.root.rglob("*.part")).unlink()
            self.assertFalse(self.checkpoint().json["media"])
            for i in [2, 1, 0]:
                result = self.send_part(data, i)
            self.assertTrue(result.json["complete"])
            next(p for p in self.root.rglob("*") if p.is_file()).unlink()
            self.assertFalse(self.checkpoint().json["media"])
            for i in [1, 0, 2]:
                result = self.send_part(data, i)
            self.assertTrue(result.json["complete"])

    def test_only_stale_incomplete_media_expire(self):
        self.upload([POST])
        original = image_bytes()
        self.chunk(original)
        with patch.object(personal, "MAX_CHUNK", 32):
            self.send_part(image_bytes(color="pink"), 1)
        self.chunk(b"x", slot=1, total=55)
        self.db.execute("UPDATE site_import_media SET pending_at=now()-interval '8 days' WHERE owner_id=%s",
                        (self.member['id'],))
        self.chunk(b"x", slot=2, total=65)
        personal.expire_uploads(self.db)
        row = self.db.execute("SELECT * FROM site_import_accounts WHERE owner_id=%s", (self.member['id'],)).fetchone()
        self.assertEqual((row["media_bytes"], row["media_slots"]), (len(original) + 65, 2))
        self.assertEqual(len(list(self.root.rglob("*.part"))), 1)
        with self.client.get(MEDIA + "0") as res:
            self.assertEqual(res.data, original)


class ConcurrentPersonalUploadTests(TestCase):
    def test_concurrent_http_chunks_share_one_reservation_and_reassemble_exactly(self):
        from threading import Barrier, Thread
        from urllib.request import Request, urlopen
        from werkzeug.serving import make_server

        with connect() as db:
            owner = db.execute("""INSERT INTO site_users(username,password_hash,role)
                VALUES ('import_parallel','-','user') RETURNING id""").fetchone()

        def remove_owner():
            with connect() as db:
                db.execute("DELETE FROM site_users WHERE id=%s", (owner["id"],))

        self.addCleanup(remove_owner)
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(personal, "ROOT", root))
        app = Flask(__name__)
        app.register_blueprint(personal.imports)

        @app.before_request
        def authenticate():
            g.site_user = owner

        server = make_server("127.0.0.1", 0, app, threaded=True)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.shutdown)
        origin = f"http://127.0.0.1:{server.server_port}"

        with app.test_client() as client:
            self.assertEqual(client.post(BASE + "/import", json={**PROFILE, "entries": [POST]}).status_code, 200)
        out = io.BytesIO()
        Image.new("RGB", (2048, 2100), "navy").save(out, "PNG", compress_level=0)
        data = out.getvalue()
        self.enterContext(patch.object(personal, "MAX_USER_BYTES", len(data)))
        width = personal.MAX_CHUNK
        parts = [data[i:i+width] for i in range(0, len(data), width)]
        self.assertEqual(len(parts), 4)
        hashes = [hashlib.sha256(p).hexdigest() for p in parts]
        upload = hashlib.sha256("".join(hashes).encode()).hexdigest()
        gate = Barrier(4, timeout=10)

        def submit(i):
            url = (origin + MEDIA + f"0?offset={i*width}&total={len(data)}&upload={upload}&part={hashes[i]}")
            request = Request(url, data=parts[i], headers={"Content-Type": "application/octet-stream"})
            gate.wait()
            with urlopen(request, timeout=12) as response:
                return json.load(response)["complete"]

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(sorted(pool.map(submit, (2, 3, 0, 1))), [False, False, False, True])
        with urlopen(origin + MEDIA + "0", timeout=5) as res:
            self.assertEqual(res.read(), data)
        with connect() as db:
            usage = db.execute("SELECT media_bytes,media_slots FROM site_import_accounts WHERE owner_id=%s",
                               (owner["id"],)).fetchone()
        self.assertEqual(usage, {"media_bytes": len(data), "media_slots": 1})
        self.assertEqual([p.stat().st_size for p in root.rglob("*") if p.is_file()], [len(data)])
