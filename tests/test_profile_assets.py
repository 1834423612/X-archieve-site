import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from worker.database import connect
from worker.ingest import exclude, ingest_page
from worker.media import publish_file
from worker.reader import accounts


class ProfileAssetsTest(unittest.TestCase):
    def test_profile_image_survives_deleting_post(self):
        with (
            connect() as db,
            tempfile.TemporaryDirectory() as tmp,
            patch.dict("os.environ", {"ARCHIVE_MEDIA_ROOT": "unused"}),
        ):
            root = Path(tmp)
            a = {
                "id": "650",
                "handle": "folio",
                "avatar": "https://pbs.twimg.com/profile_images/example.png",
            }
            ingest_page(db, {"posts": [{"id": "651", "text": "hello", "author": a}]})
            ingest_page(db, {"posts": [{"id": "652", "text": "world", "author": a}]})
            rows = db.execute(
                "SELECT variant_id FROM media_variants JOIN media_slots USING(slot_id) WHERE user_snapshot_id IS NOT NULL"
            ).fetchall()
            self.assertEqual(len(rows), 1)
            f = root / "avatar.png"
            Image.new("RGB", (4, 4)).save(f)
            with patch.dict("os.environ", {"ARCHIVE_MEDIA_ROOT": tmp, "ARCHIVE_STORAGE": "local"}):
                publish_file(db, rows[0]["variant_id"], f)
            exclude(db, "651")
            self.assertEqual(accounts(db, "650")["avatar"], f"/api/media/{rows[0]['variant_id']}")
            db.rollback()
