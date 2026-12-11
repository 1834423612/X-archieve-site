import unittest

from worker.database import connect
from worker.ingest import exclude, ingest_page
from worker.sources import convert


class SourceEvidenceTest(unittest.TestCase):
    def test_record_replay_after_nested_quote_deleted(self):
        item = {
            "type": "status",
            "id": "951",
            "text": "parent",
            "author": {"id": "95", "screen_name": "folio"},
            "quote": {
                "type": "status",
                "id": "952",
                "text": "purge this content",
                "author": {"id": "96", "screen_name": "other"},
            },
            "authorization": "private",
            "likes": 12,
        }
        with connect() as db:
            ingest_page(db, {"posts": convert(item, False)}, "fxembed")
            exclude(db, "952")
            row = db.execute("SELECT body FROM source_records WHERE post_id='951'").fetchone()
            self.assertEqual(row["body"]["likes"], 12)
            self.assertNotIn("purge this content", str(row))
            self.assertNotIn("authorization", row["body"])
            self.assertFalse(db.execute("SELECT 1 FROM source_records WHERE post_id='952'").fetchone())
            db.rollback()
