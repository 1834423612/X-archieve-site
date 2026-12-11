import json
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from worker.database import connect
from worker.imports import import_collection, import_gallery
from worker.ingest import ingest_page
from worker.reader import feed


class ImportTests(unittest.TestCase):
    def test_likes_keep_text_without_author_then_merge(self):
        with connect() as db, tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "like.js"
            path.write_text(
                'window.YTD.like.part0 = [{"like":{"tweetId":"9007199254740993111","fullText":"before removal"}}];'
            )
            import_collection(db, path)
            row = feed(db, {"collection": "liked"})["posts"][0]
            self.assertEqual(row["text"], "before removal")
            self.assertIsNone(row["author"]["id"])
            ingest_page(
                db, {"posts": [{"id": row["id"], "author": {"id": "711"}, "text": "full enriched text"}]}
            )
            self.assertEqual(len(feed(db, {"collection": "liked"})["posts"]), 1)
            self.assertEqual(feed(db, {"collection": "liked"})["posts"][0]["author"]["id"], "711")
            db.rollback()

    def test_gallery_sidecars_and_bytes(self):
        with connect() as db, tempfile.TemporaryDirectory() as tmp:
            from unittest.mock import patch

            root = Path(tmp)
            with patch.dict("os.environ", {"ARCHIVE_STORAGE": "local", "ARCHIVE_MEDIA_ROOT": tmp}):
                row = {
                    "tweet_id": 90071992547409939,
                    "retweet_id": 0,
                    "author": {"id": 722, "name": "gallery", "nick": "Gallery"},
                    "content": "图",
                    "date": "2025-01-01 00:00:00",
                    "count": 1,
                }
                stem = "90071992547409939_0"
                (root / (stem + ".post.json")).write_text(json.dumps(row))
                (root / (stem + "_1.media.json")).write_text(
                    json.dumps({**row, "num": 1, "type": "photo", "extension": "png"})
                )
                Image.new("RGB", (4, 4)).save(root / (stem + "_1.png"))
                self.assertEqual(import_gallery(db, root)["saved"], 1)
                result = feed(db, {"q": "图"})["posts"][0]
                self.assertIsNotNone(result["media"][0]["url"])
                self.assertEqual(result["id"], str(row["tweet_id"]))
            db.rollback()
