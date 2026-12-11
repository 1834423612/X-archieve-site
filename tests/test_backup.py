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
