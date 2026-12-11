import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from worker.database import connect
from worker.ingest import exclude, ingest_page
from worker.media import collect_replica, publish_file, record_bytes


class MockBucket:
    def __init__(self):
        self.objects = {}

    def upload_file(self, path, bucket, key, ExtraArgs):
        self.objects[bucket, key] = Path(path).read_bytes()

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self.objects[Bucket, Key])}

    def delete_object(self, Bucket, Key):
        self.objects.pop((Bucket, Key), None)


class R2ContractTest(unittest.TestCase):
    def test_readback_checked_and_failed_delete_can_retry(self):
        client = MockBucket()
        with (
            connect() as db,
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(
                "os.environ",
                {"ARCHIVE_STORAGE": "r2", "R2_BUCKET": "fixture", "ARCHIVE_INTENT_DIR": tmp + "/intent"},
            ),
            patch("worker.media.bucket_client", return_value=client),
        ):
            image = Path(tmp) / "a.png"
            Image.new("RGB", (4, 4)).save(image)
            ingest_page(
                db, {"posts": [{"id": "321", "author": {"id": "31"}, "media": [{"kind": "image"}]}]}
            )
            vid = db.execute(
                "SELECT variant_id FROM media_variants ORDER BY variant_id DESC LIMIT 1"
            ).fetchone()["variant_id"]
            rid = publish_file(db, vid, image)
            self.assertEqual(record_bytes(db, vid), image.read_bytes())
            exclude(db, "321")
            with (
                patch.object(client, "delete_object", side_effect=OSError("offline")),
                self.assertRaises(OSError),
            ):
                collect_replica(db, rid)
            self.assertTrue(
                db.execute("SELECT retired FROM object_replicas WHERE replica_id=%s", (rid,)).fetchone()[
                    "retired"
                ]
            )
            collect_replica(db, rid)
            self.assertFalse(client.objects)
            db.rollback()
