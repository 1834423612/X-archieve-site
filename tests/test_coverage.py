import unittest
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from worker.api import app
from worker.backup import export_bundle, restore_bundle
from worker.database import connect
from worker.ingest import exclude, queue
from worker.jobs import claim, handle_failure, process, schedule
from worker.media import UpstreamError


class CoverageTest(unittest.TestCase):
    def test_window_requires_key_and_consent_and_reports_observed_range(self):
        with connect() as db, patch("worker.api.connect", return_value=nullcontext(db)):
            client = app.test_client()
            args = {"handle": "@case", "since": "2025-01-01", "until": "2025-01-02", "confirmPaid": True}
            with patch.dict("os.environ", {"TWITTERAPI_IO_KEY": ""}):
                self.assertEqual(client.post("/api/backfill", json=args).status_code, 409)
            with patch.dict("os.environ", {"TWITTERAPI_IO_KEY": "test"}):
                self.assertEqual(
                    client.post("/api/backfill", json={**args, "confirmPaid": False}).status_code, 400
                )
                self.assertEqual(
                    client.post("/api/backfill", json={**args, "until": "2024-01-01"}).status_code, 400
                )
                queued = client.post("/api/backfill", json=args)
                self.assertEqual(queued.status_code, 202)
                self.assertEqual(client.post("/api/backfill", json=args).json["id"], queued.json["id"])
                item = client.get("/api/status").json["coverage"][0]
                self.assertEqual(
                    (item["target"], item["provider"], item["mode"], item["pages"]),
                    ("case", "twitterapi", "window", 0),
                )
                self.assertIsNone(item["observedFrom"])

                def row(pid, stamp, **fields):
                    return {
                        "id": pid,
                        "createdAt": stamp,
                        "author": {"id": "4", "userName": "case"},
                        **fields,
                    }

                midnight = "2025-01-01T00:00:00+00:00"
                last = "2025-01-01T23:59:59+00:00"
                payload = {
                    "tweets": [
                        row("310", midnight, quoted_tweet=row("315", "2020-01-01T00:00:00Z")),
                        row("311", last),
                        row("312", "2025-01-02T00:00:00Z"),
                        row("313", "2024-12-31T23:59:59Z"),
                    ],
                    "has_next_page": False,
                }
                with patch("worker.sources.request_json", return_value=payload):
                    process(db, claim(db))
                item = client.get("/api/status").json["coverage"][0]
                self.assertEqual(
                    (
                        item["requestedFrom"],
                        item["requestedUntil"],
                        item["observedFrom"],
                        item["observedUntil"],
                    ),
                    (midnight, "2025-01-02T00:00:00+00:00", midnight, last),
                )
                self.assertEqual((item["pages"], item["state"]), (1, "endpoint_exhausted"))
                saved = db.execute(
                    "SELECT post_id FROM posts WHERE NOT is_stub ORDER BY post_id"
                ).fetchall()
                self.assertEqual([r["post_id"] for r in saved], ["310", "311", "315"])
            db.rollback()

    def test_lookup_404_visible_before_first_page_and_does_not_reschedule(self):
        with connect() as db, patch("worker.api.connect", return_value=nullcontext(db)):
            db.execute("INSERT INTO targets(handle,source) VALUES ('example','fxembed')")
            schedule(db)
            job = claim(db)
            with (
                patch("worker.sources.request_json", return_value={"code": 404}),
                self.assertRaises(UpstreamError) as error,
            ):
                process(db, job)
            handle_failure(db, job, error.exception)
            schedule(db)
            self.assertIsNone(claim(db))
            row = app.test_client().get("/api/status").json["coverage"][0]
            self.assertEqual(
                (
                    row["target"],
                    row["mode"],
                    row["provider"],
                    row["jobState"],
                    row["error"],
                    row["pages"],
                ),
                ("example", "timeline", "fxembed", "paused", "http_404", 0),
            )
            db.rollback()

    def test_coverage_from_completed_job_survives_portable_restore(self):
        with (
            connect() as db,
            TemporaryDirectory() as temp,
            patch("worker.api.connect", return_value=nullcontext(db)),
        ):
            root = Path(temp)
            queue(db, "status", "evidence", {"id": "997", "source": "fxembed"})
            with patch(
                "worker.sources.request_json",
                return_value={"status": {"id": "997", "author": {"id": "1"}, "created_timestamp": 1000}},
            ):
                process(db, claim(db))
            export_bundle(db, root / "backup.zip")
            db.rollback()
            restore_bundle(db, root / "backup.zip", root)
            row = app.test_client().get("/api/status").json["coverage"][0]
            self.assertEqual(
                (row["target"], row["mode"], row["provider"], row["observedFrom"], row["pages"]),
                ("997", "status", "fxembed", "1970-01-01T00:16:40+00:00", 1),
            )
            db.rollback()

    def test_excluded_failure_advances_to_real_cursor(self):
        with connect() as db:
            exclude(db, "416")
            queue(
                db, "timeline", "case-run", {"scope": "case-run", "handle": "case", "source": "fxembed"}
            )
            payload = {
                "results": [
                    {"id": "416", "author": {}},
                    {"id": "417", "author": {"id": "4"}, "created_timestamp": 12345},
                ],
                "cursor": {"bottom": "real-next"},
            }
            with patch("worker.sources.request_json", return_value=payload):
                process(db, claim(db))
            page = db.execute(
                "SELECT cursor,pages FROM source_progress WHERE scope='case-run:fxembed'"
            ).fetchone()
            self.assertEqual(page, {"cursor": "real-next", "pages": 1})
            self.assertFalse(db.execute("SELECT 1 FROM parse_failures").fetchone())
            db.rollback()
