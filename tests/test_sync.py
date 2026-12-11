import unittest
from unittest.mock import patch

from worker.database import connect
from worker.ingest import queue
from worker.jobs import claim, process
from worker.sources import convert, fetch_page


class SyncTests(unittest.TestCase):
    def test_fx_reply_reposter_and_stable_target(self):
        r = {
            "id": "300",
            "author": {"id": "3"},
            "text": "reply",
            "replying_to": {"status": "250"},
            "reposted_by": {"id": "4", "screen_name": "curator"},
        }
        p = convert(r, False)[0]
        self.assertEqual((p["kind"], p["replyTo"], p["owner"]["id"]), ("repost", "250", "4"))
        with patch(
            "worker.sources.request_json", return_value={"results": [], "cursor": {"bottom": None}}
        ) as get:
            fetch_page("fxembed", "timeline", "id:4", None)
            self.assertIn("/profile/id:4/statuses", get.call_args.args[0])

    def test_incremental_scan_reaches_previous_head(self):
        with connect() as db:
            queue(
                db,
                "timeline",
                "test:overflow",
                {
                    "handle": "folio",
                    "source": "fxembed",
                    "scope": "overflow",
                    "recent": True,
                    "anchors": ["300"],
                },
            )
            with patch.dict("os.environ", {"ARCHIVE_PAGES_PER_RUN": "20"}):
                for n in ("350", "340", "330", "320", "300"):
                    db.execute("UPDATE jobs SET run_after=now() WHERE dedupe_key='test:overflow'")
                    j = claim(db)
                    self.assertIsNotNone(j)
                    p = {"id": n, "text": "a", "author": {"id": "3", "handle": "folio"}}
                    with patch("worker.jobs.fetch_page", return_value=([p], "c" + n)):
                        process(db, j)
            self.assertEqual(
                db.execute("SELECT state FROM jobs WHERE job_id=%s", (j["job_id"],)).fetchone()["state"],
                "succeeded",
            )
            db.rollback()
