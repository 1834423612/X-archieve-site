import unittest
from unittest.mock import patch

from worker.database import connect
from worker.ingest import exclude, queue
from worker.jobs import claim, process


class QuarantineTests(unittest.TestCase):
    def test_good_and_bad_records_keep_evidence_without_advancing_cursor(self):
        with connect() as db:
            queue(
                db,
                "timeline",
                "parse-test",
                {"handle": "folio", "source": "fxembed", "scope": "parse-test"},
            )
            j = claim(db)
            payload = {
                "results": [
                    {"id": "81", "text": "ok", "author": {"id": "8"}},
                    {"id": "82", "text": "inspectable", "author": {}, "api_key": "private"},
                ],
                "cursor": {"bottom": "next"},
            }
            with patch("worker.sources.request_json", return_value=payload):
                process(db, j)
            self.assertTrue(db.execute("SELECT 1 FROM posts WHERE post_id='81'").fetchone())
            f = db.execute("SELECT body FROM parse_failures WHERE post_id='82'").fetchone()
            self.assertEqual(f["body"]["text"], "inspectable")
            self.assertNotIn("api_key", f["body"])
            self.assertEqual(
                db.execute("SELECT state FROM jobs WHERE job_id=%s", (j["job_id"],)).fetchone()["state"],
                "paused",
            )
            self.assertFalse(
                db.execute(
                    "SELECT cursor FROM source_progress WHERE scope='parse-test:fxembed' AND cursor='next'"
                ).fetchone()
            )
            exclude(db, "82")
            self.assertFalse(db.execute("SELECT 1 FROM parse_failures WHERE post_id='82'").fetchone())
            db.rollback()
