import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from worker.backup import apply_journal, export_bundle, restore_bundle
from worker.database import connect
from worker.ingest import exclude, ingest_page
from worker.journal import allow_future, remember, remember_rule


class DecisionTests(unittest.TestCase):
    def test_old_and_new_snapshots_after_releasing_a_post(self):
        with tempfile.TemporaryDirectory() as tmp, connect() as db:
            root = Path(tmp)
            journal = root / "journal"
            post = {"id": "681", "author": {"id": "680"}, "text": "first copy"}
            with patch.dict("os.environ", {"ARCHIVE_JOURNAL_DIR": str(journal)}):
                ingest_page(db, {"posts": [post]})
                export_bundle(db, root / "before.zip")
                remember("681")
                exclude(db, "681")
                export_bundle(db, root / "excluded.zip")
                allow_future(db, "681")
                self.assertIsNone(
                    db.execute("SELECT 1 FROM post_versions WHERE post_id='681'").fetchone()
                )
                ingest_page(db, {"posts": [{**post, "text": "later copy"}]})
                export_bundle(db, root / "after.zip")
                db.rollback()
                remember_rule("680", "a" * 64)
                for filename in ("before.zip", "excluded.zip", "after.zip"):
                    restore_bundle(db, root / filename, journal)
                    self.assertIsNone(
                        db.execute("SELECT 1 FROM exclusions WHERE post_id='681'").fetchone()
                    )
                    self.assertTrue(
                        db.execute("SELECT 1 FROM media_rules WHERE user_id='680'").fetchone()
                    )
                    rows = db.execute(
                        "SELECT full_text FROM post_versions WHERE post_id='681'"
                    ).fetchall()
                    self.assertEqual(
                        [r["full_text"] for r in rows], ["later copy"] if filename == "after.zip" else []
                    )
                    db.rollback()
                remember("681")
                apply_journal(db, journal)
                self.assertTrue(db.execute("SELECT 1 FROM exclusions WHERE post_id='681'").fetchone())
                db.rollback()

    def test_restored_journal_survives_a_second_recovery(self):
        with tempfile.TemporaryDirectory() as tmp, connect() as db:
            root = Path(tmp)
            supplied = root / "supplied"
            local = root / "local"
            supplied.mkdir()
            (supplied / "691").touch()
            row = {"id": "691", "author": {"id": "690"}, "text": "older snapshot"}
            ingest_page(db, {"posts": [row]})
            export_bundle(db, root / "old.zip")
            db.rollback()
            with patch.dict("os.environ", {"ARCHIVE_JOURNAL_DIR": str(local)}):
                restore_bundle(db, root / "old.zip", supplied)
                db.rollback()
                self.assertTrue((local / "691").is_file())
                restore_bundle(db, root / "old.zip", local)
                self.assertIsNone(
                    db.execute("SELECT 1 FROM post_versions WHERE post_id='691'").fetchone()
                )
                db.rollback()
