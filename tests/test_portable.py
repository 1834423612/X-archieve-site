import json
import os
import subprocess
import tempfile
import unittest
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
                with zipfile.ZipFile(root / "damaged.zip", "w") as dst:
                    for name in src.namelist():
                        dst.writestr(name, b"bad" if name == row["media"][0]["url"] else src.read(name))
            with self.assertRaises(ValueError):
                verify_reader(root / "damaged.zip")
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
