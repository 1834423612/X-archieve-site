import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from worker.backup import export_bundle, remember, restore_bundle
from worker.database import connect
from worker.ingest import ingest_page
from worker.reader import feed


class BackupTests(unittest.TestCase):
    def test_old_bundle_obeys_new_journal(self):
        with tempfile.TemporaryDirectory() as dirname, connect() as db:
            root = Path(dirname)
            with patch.dict("os.environ", {"ARCHIVE_JOURNAL_DIR": str(root / "journal")}):
                for pid in ("811", "812"):
                    ingest_page(
                        db, {"posts": [{"id": pid, "author": {"id": "800"}, "text": "backup " + pid}]}
                    )
                dest = root / "backup.zip"
                export_bundle(db, dest)
                db.rollback()
                remember("811")
                restore_bundle(db, dest, root / "journal")
                self.assertEqual([p["id"] for p in feed(db, {"q": "backup"})["posts"]], ["812"])
                db.rollback()

    def test_version_dates_and_earlier_format_two_archive(self):
        import json
        import zipfile

        with tempfile.TemporaryDirectory() as dirname, connect() as db:
            root = Path(dirname)
            journal = root / "journal"
            journal.mkdir()
            ingest_page(db, {"posts": [{"id": "841", "text": "old text", "author": {"id": "840"}}]})
            db.execute("UPDATE post_versions SET observed_at='2020-02-01T01:00:00Z' WHERE post_id='841'")
            export_bundle(db, root / "new.zip")
            db.rollback()
            restore_bundle(db, root / "new.zip", journal)
            self.assertEqual(
                db.execute(
                    "SELECT extract(year FROM observed_at) y FROM post_versions WHERE post_id='841'"
                ).fetchone()["y"],
                2020,
            )
            db.rollback()
            with zipfile.ZipFile(root / "new.zip") as src, zipfile.ZipFile(root / "old.zip", "w") as dst:
                for f in src.namelist():
                    if f in ("parseFailures.jsonl", "versionTimes.jsonl", "manifest.json"):
                        continue
                    dst.writestr(f, src.read(f))
                manifest = json.loads(src.read("manifest.json"))
                manifest["format"] = 2
                manifest["metadata"].pop("parseFailures", None)
                manifest["metadata"].pop("versionTimes", None)
                dst.writestr("manifest.json", json.dumps(manifest))
            self.assertEqual(restore_bundle(db, root / "old.zip", journal)["recordSnapshots"], 1)
            db.rollback()
