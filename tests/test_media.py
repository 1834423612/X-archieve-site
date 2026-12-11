import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from worker.database import connect
from worker.ingest import exclude, ingest_page
from worker.media import collect_replica, publish_file, record_bytes, validated_url


class MediaTest(unittest.TestCase):
    def test_reject_untrusted_network_destinations(self):
        for url in (
            "http://pbs.twimg.com/x",
            "https://pbs.twimg.com.evil.test/x",
            "https://user@pbs.twimg.com/x",
            "https://127.0.0.1/a",
        ):
            with self.assertRaises(ValueError):
                validated_url(url)

    def test_shared_object_gc_and_fresh_generation(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict("os.environ", {"ARCHIVE_STORAGE": "local", "ARCHIVE_MEDIA_ROOT": directory}),
        ):
            image = Path(directory) / "input.png"
            Image.new("RGB", (3, 3), (80, 120, 160)).save(image)
            with connect() as db:
                for pid in ("701", "702", "703"):
                    ingest_page(
                        db,
                        {
                            "posts": [
                                {
                                    "id": pid,
                                    "author": {"id": "700"},
                                    "text": "file",
                                    "media": [{"kind": "image", "url": None}],
                                }
                            ]
                        },
                    )

                def vid(pid):
                    return db.execute(
                        "SELECT variant_id FROM media_variants JOIN media_slots USING(slot_id) JOIN post_versions ON version_id=post_version_id WHERE post_id=%s",
                        (pid,),
                    ).fetchone()["variant_id"]

                a, b, c = map(vid, ("701", "702", "703"))
                first = publish_file(db, a, image)
                dimensions = db.execute(
                    "SELECT width,height FROM media_variants WHERE variant_id=%s", (a,)
                ).fetchone()
                self.assertEqual(dimensions, {"width": 3, "height": 3})
                self.assertEqual(first, publish_file(db, b, image))
                exclude(db, "701")
                self.assertFalse(
                    db.execute(
                        "SELECT retired FROM object_replicas WHERE replica_id=%s", (first,)
                    ).fetchone()["retired"]
                )
                exclude(db, "702")
                second = publish_file(db, c, image)
                self.assertNotEqual(first, second)
                collect_replica(db, first)
                self.assertEqual(record_bytes(db, c), image.read_bytes())
                db.rollback()
