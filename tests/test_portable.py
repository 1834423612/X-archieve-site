import json
import os
import subprocess
import tempfile
import unittest
import unittest.mock
import zipfile
from pathlib import Path

from PIL import Image

from worker.database import connect
from worker.ingest import ingest_page
from worker.media import publish_file
from worker.portable import export_reader, verify_reader


class PortableTest(unittest.TestCase):
    def test_account_boundary_verified_bytes_and_literal_article(self):
        with tempfile.TemporaryDirectory() as tmp, connect() as db:
            root = Path(tmp)
            text = "<script>window.untrusted=true</script>"
            for pid, uid in [("301", "30"), ("402", "40")]:
                ingest_page(
                    db,
                    {
                        "posts": [
                            {
                                "id": pid,
                                "author": {"id": uid, "name": "author " + uid},
                                "text": text if uid == "30" else "private unrelated",
                                "quoteId": "402" if uid == "30" else None,
                                "media": [{"kind": "image"}],
                            }
                        ]
                    },
                )
            vid = db.execute(
                "SELECT variant_id FROM media_variants JOIN media_slots USING(slot_id) JOIN post_versions ON post_version_id=version_id WHERE post_id='301'"
            ).fetchone()["variant_id"]
            file = root / "img.png"
            Image.new("RGB", (4, 6)).save(file)
            publish_file(db, vid, file)
            dest = root / "account.zip"
            self.assertEqual(export_reader(db, dest, "30")["events"], 1)
            verify_reader(dest)
            with zipfile.ZipFile(dest) as src:
                row = json.loads(src.read("events.jsonl"))
                self.assertEqual(row["id"], "301")
                self.assertEqual(row["text"], text)
                self.assertEqual(src.read(row["media"][0]["url"]), file.read_bytes())
                self.assertNotIn(b"private unrelated", src.read("data.js"))
                self.assertNotIn(b"<script>", src.read("data.js"))
                self.assertNotIn(b"https://", src.read("index.html"))
                guide = src.read("README.txt").decode("utf-8")
                for phrase in ("快速开始", "Quick start", "SHA-256", "events.jsonl", "隐私", "Privacy"):
                    self.assertIn(phrase, guide)
                account = json.loads(src.read("data/account.json"))
                self.assertEqual(account["id"], "30")
                self.assertEqual(account["name"], "author 30")
                self.assertNotIn(b"unrelated", src.read("data/account.json"))
                summary = json.loads(src.read("data/summary.json"))
                self.assertEqual(summary["events"], 1)
                self.assertEqual(summary["objects"], 1)
                self.assertEqual(summary["mediaBytes"], len(file.read_bytes()))
                self.assertEqual(src.getinfo("events.jsonl").compress_type, zipfile.ZIP_DEFLATED)
                self.assertEqual(src.getinfo(row["media"][0]["url"]).compress_type, zipfile.ZIP_STORED)
                with zipfile.ZipFile(root / "damaged.zip", "w") as dst:
                    for name in src.namelist():
                        dst.writestr(name, b"bad" if name == row["media"][0]["url"] else src.read(name))
            with self.assertRaises(ValueError):
                verify_reader(root / "damaged.zip")
            db.rollback()

    def test_cloud_plan_contains_no_media_bytes_and_only_verified_refs(self):
        with tempfile.TemporaryDirectory() as tmp, connect() as db:
            root = Path(tmp)
            ingest_page(db, {"posts": [
                {"id": pid, "author": {"id": "30", "name": "author 30"}, "text": pid,
                 "media": [{"kind": "image"}]} for pid in ("331", "332")
            ]})
            file = root / "proof.png"
            Image.new("RGB", (6, 7)).save(file)
            for variant in db.execute(
                """SELECT variant_id FROM media_variants JOIN media_slots USING(slot_id)
                   JOIN post_versions ON post_version_id=version_id WHERE post_id IN ('331','332')"""
            ).fetchall():
                publish_file(db, variant["variant_id"], file)
            plan = {}
            dest = root / "metadata.zip"
            with unittest.mock.patch("worker.portable.open_object", side_effect=AssertionError("local media")):
                manifest = export_reader(db, dest, "30", media_plan=plan)
            self.assertEqual(manifest["events"], 2)
            self.assertEqual(len(plan), 1)
            with zipfile.ZipFile(dest) as src:
                entries = [json.loads(line) for line in src.read("events.jsonl").splitlines()]
                obj = next(iter(plan))
                self.assertNotIn(obj, src.namelist())
                self.assertEqual({e["media"][0]["url"] for e in entries}, {obj})
                self.assertEqual(json.loads(src.read("manifest.json"))["files"][obj], plan[obj]["object_sha256"])
            db.rollback()

    @unittest.skipUnless(
        os.getenv("ARCHIVE_BROWSER_TESTS") == "1", "set ARCHIVE_BROWSER_TESTS=1 to test offline Chromium"
    )
    def test_file_viewer_plays_and_seeks(self):
        from fractions import Fraction

        import av

        from worker.database import ROOT

        with tempfile.TemporaryDirectory() as tmp, connect() as db:
            root = Path(tmp)
            movie = root / "movie.mp4"
            with av.open(str(movie), "w") as mux:
                track = mux.add_stream("libx264", rate=2)
                track.width, track.height, track.pix_fmt = 32, 24, "yuv420p"
                for i in range(140):
                    frame = av.VideoFrame(32, 24, "yuv420p")
                    frame.pts, frame.time_base = i, Fraction(1, 2)
                    for plane in frame.planes:
                        plane.update(bytes([i % 250]) * plane.buffer_size)
                    mux.mux(track.encode(frame))
                mux.mux(track.encode())
            picture = root / "photo.png"
            Image.new("RGB", (4, 6)).save(picture)
            for pid, kind, file in [("391", "image", picture), ("392", "video", movie)]:
                row = {
                    "id": pid,
                    "author": {"id": "39", "name": "离线测试"},
                    "text": "照片样本" if kind == "image" else "录像",
                    "media": [{"kind": kind}],
                }
                if kind == "video":
                    row.update(article="海岸长文和录像", quoteId="391")
                ingest_page(db, {"posts": [row]})
                vid = db.execute(
                    "SELECT variant_id FROM media_variants JOIN media_slots USING(slot_id) JOIN post_versions ON post_version_id=version_id WHERE post_id=%s",
                    (pid,),
                ).fetchone()["variant_id"]
                publish_file(db, vid, file)
            export_reader(db, root / "reading.zip", "39")
            with zipfile.ZipFile(root / "reading.zip") as archive:
                archive.extractall(root / "offline")
            subprocess.run(
                [
                    "node",
                    str(ROOT / "web/scripts/test-offline-reader.mjs"),
                    str(root / "offline/index.html"),
                ],
                check=True,
                timeout=50,
            )
            db.rollback()
