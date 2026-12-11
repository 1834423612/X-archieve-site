import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from worker.backup import export_bundle, restore_bundle
from worker.database import connect
from worker.ingest import ingest_page
from worker.media import publish_file, reap_uploads


class RecoveryTests(unittest.TestCase):
    def test_rollback_removes_untracked_generation_on_reconciliation(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(
                "os.environ",
                {
                    "ARCHIVE_STORAGE": "local",
                    "ARCHIVE_MEDIA_ROOT": tmp + "/media",
                    "ARCHIVE_INTENT_DIR": tmp + "/intents",
                },
            ),
        ):
            f = Path(tmp) / "a.png"
            Image.new("RGB", (3, 3)).save(f)
            with connect() as db:
                ingest_page(
                    db, {"posts": [{"id": "432", "author": {"id": "43"}, "media": [{"kind": "image"}]}]}
                )
                vid = db.execute(
                    "SELECT variant_id FROM media_variants ORDER BY variant_id DESC LIMIT 1"
                ).fetchone()["variant_id"]
                publish_file(db, vid, f)
                self.assertTrue(list((Path(tmp) / "media").rglob("*")))
                db.rollback()
                reap_uploads(db)
                self.assertFalse([p for p in (Path(tmp) / "media").rglob("*") if p.is_file()])

    def test_existing_image_survives_rule_and_backup(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(
                "os.environ",
                {
                    "ARCHIVE_STORAGE": "local",
                    "ARCHIVE_MEDIA_ROOT": tmp + "/media",
                    "ARCHIVE_INTENT_DIR": tmp + "/intents",
                },
            ),
        ):
            root = Path(tmp)
            (root / "journal").mkdir()
            f = root / "a.png"
            Image.new("RGB", (3, 3)).save(f)
            with connect() as db:
                ingest_page(
                    db, {"posts": [{"id": "532", "author": {"id": "53"}, "media": [{"kind": "image"}]}]}
                )
                vid = db.execute(
                    "SELECT variant_id FROM media_variants ORDER BY variant_id DESC LIMIT 1"
                ).fetchone()["variant_id"]
                publish_file(db, vid, f)
                db.execute(
                    "INSERT INTO media_rules SELECT '53',object_sha256 FROM media_variants WHERE variant_id=%s",
                    (vid,),
                )
                export_bundle(db, root / "bundle.zip")
                db.rollback()
                restore_bundle(db, root / "bundle.zip", root / "journal")
                self.assertEqual(
                    db.execute(
                        "SELECT state FROM media_variants ORDER BY variant_id DESC LIMIT 1"
                    ).fetchone()["state"],
                    "verified",
                )
                db.rollback()
