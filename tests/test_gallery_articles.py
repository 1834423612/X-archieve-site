import json
import tempfile
import unittest
from pathlib import Path

from worker.database import connect
from worker.imports import import_gallery
from worker.reader import detail


class GalleryArticleTests(unittest.TestCase):
    def test_article_document_is_read_as_text(self):
        with connect() as db, tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p = {
                "tweet_id": 70101,
                "retweet_id": 0,
                "author": {"id": 701, "name": "writer"},
                "content": "导言",
                "count": 1,
            }
            (root / "70101_0.post.json").write_text(json.dumps(p))
            (root / "70101_0_1.media.json").write_text(
                json.dumps({**p, "num": 1, "type": "article:html", "extension": "html"})
            )
            (root / "70101_0_1.html").write_text(
                "<article><h1>Article</h1><p>可归档正文</p><script>external()</script></article>"
            )
            self.assertEqual(import_gallery(db, root)["saved"], 1)
            row = detail(db, "70101")["post"]
            self.assertIn("可归档正文", row["article"])
            self.assertNotIn("external", row["article"])
            self.assertEqual(row["media"], [])
            db.rollback()
