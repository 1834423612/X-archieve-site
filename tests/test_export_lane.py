"""Reading ZIPs must be claimable independently of provider and media workers."""

import tempfile
import threading
import unittest
from contextlib import contextmanager, nullcontext
from unittest.mock import patch
from uuid import uuid4

from worker import export_jobs, jobs
from worker.api import app
from worker.database import connect
from worker.ingest import LOCK, guard, queue


class ExportLaneTests(unittest.TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)

    def enqueue(self, kind):
        key = str(uuid4())
        payload = {"source": "fxembed"} if kind == "timeline" else {}
        if kind == "reading_export":
            payload = {"exportId": key}
        queue(self.db, kind, key, payload)

    def test_one_export_worker_with_or_without_separate_media_workers(self):
        for configured, downloads in [(0, 0), (2, 2), (20, 4)]:
            with patch.dict("os.environ", {"ARCHIVE_MEDIA_WORKERS": str(configured)}):
                lanes = jobs.queue_lanes()
            self.assertEqual(lanes.count("export"), 1)
            self.assertEqual(lanes.count("download"), downloads)
            self.assertEqual(len(lanes), downloads + 2)
            self.assertNotIn("all", lanes)

    def test_export_exclusivity_and_provider_cooldown(self):
        for kind in ("reading_export", "timeline", "gc", "download"):
            self.enqueue(kind)
        self.db.execute("UPDATE jobs SET priority=1 WHERE job_type='download'")
        self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed',now()+interval '1 hour')")
        self.assertEqual(jobs.claim(self.db, lane="export")["job_type"], "reading_export")
        self.assertIsNone(jobs.claim(self.db, lane="export"))
        self.assertEqual(jobs.claim(self.db, lane="download")["job_type"], "download")
        self.assertEqual(jobs.claim(self.db, lane="source")["job_type"], "gc")
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.db.execute("DELETE FROM provider_cooldowns")
        self.assertEqual(jobs.claim(self.db, lane="source")["job_type"], "timeline")

    def test_non_export_lanes_never_take_ready_or_expired_export_leases(self):
        self.enqueue("reading_export")
        with patch.dict("os.environ", {"ARCHIVE_MEDIA_WORKERS": "0"}):
            combined = jobs.queue_lanes()[0]
        for lane in ("source", "download", combined):
            self.assertIsNone(jobs.claim(self.db, lane=lane))
        first = jobs.claim(self.db, lane="export")
        self.db.execute("UPDATE jobs SET lease_until=now()-interval '1 minute'")
        self.assertIsNone(jobs.claim(self.db, lane=combined))
        second = jobs.claim(self.db, lane="export")
        self.assertEqual(first["job_id"], second["job_id"])
        self.assertGreater(second["lease_token"], first["lease_token"])
        with self.assertRaises(jobs.LostLease):
            jobs.fence(self.db, first)

    def test_zero_media_combined_worker_keeps_downloads_and_source_jobs(self):
        with patch.dict("os.environ", {"ARCHIVE_MEDIA_WORKERS": "0"}):
            combined = jobs.queue_lanes()[0]
        for kind in ("reading_export", "timeline", "download"):
            self.enqueue(kind)
        self.assertEqual(jobs.claim(self.db, lane=combined)["job_type"], "download")
        self.assertEqual(jobs.claim(self.db, lane=combined)["job_type"], "timeline")
        self.assertIsNone(jobs.claim(self.db, lane=combined))
        # An explicit, one-shot claim still covers every job type.
        self.assertEqual(jobs.claim(self.db)["job_type"], "reading_export")

    def test_guarded_maintenance_does_not_delay_an_export_claim(self):
        self.enqueue("reading_export")
        self.db.execute("SET LOCAL lock_timeout='400ms'")
        with (
            connect() as writer,
            patch("worker.jobs.connect", return_value=nullcontext(self.db)),
            patch("worker.jobs.process") as run,
        ):
            guard(writer)
            self.assertTrue(jobs.tick(lane="export"))
            self.assertFalse(jobs.tick(lane="export"))
        run.assert_called_once()
        self.assertEqual(run.call_args.args[1]["job_type"], "reading_export")

    def test_zip_generation_does_not_hold_the_archive_writer_lock(self):
        self.enqueue("reading_export")
        job = jobs.claim(self.db, lane="export")
        self.db.execute("INSERT INTO users(user_id) VALUES ('999')")
        self.db.execute(
            "INSERT INTO reading_exports(export_id,account_id,job_id) VALUES (%s,'999',%s)",
            (job["payload"]["exportId"], job["job_id"]),
        )

        def build(db, destination, account, **kwargs):
            with connect() as writer:
                self.assertTrue(
                    writer.execute(
                        "SELECT pg_try_advisory_xact_lock(%s) available", (LOCK,)
                    ).fetchone()["available"]
                )
            destination.write_bytes(b"test")
            return {"events": 0, "missingAttachments": 0}

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict("os.environ", {"ARCHIVE_EXPORT_DIR": tmp}),
            patch("worker.export_jobs.export_reader", side_effect=build),
        ):
            jobs.process(self.db, job)
        self.assertEqual(
            self.db.execute("SELECT state FROM jobs WHERE job_id=%s", (job["job_id"],)).fetchone()[
                "state"
            ],
            "succeeded",
        )

    def test_new_zip_wakes_export_lane_only_after_transaction_commit(self):
        wake = threading.Event()
        self.db.execute("INSERT INTO users(user_id) VALUES ('999')")

        @contextmanager
        def submission():
            yield self.db
            self.assertFalse(wake.is_set(), "A worker could poll before the job is visible")

        stopped = threading.Event()
        polls = []

        def poll(**kwargs):
            polls.append(kwargs["lane"])
            if len(polls) == 2:
                stopped.set()
                return True
            return False

        with (
            patch.object(export_jobs, "_requested", wake, create=True),
            patch("worker.export_access.resolve", return_value={"999": None}),
            patch("worker.export_jobs.connect", side_effect=submission),
            patch("worker.jobs.tick", side_effect=poll),
            patch.object(stopped, "wait", side_effect=AssertionError("Slept through a queued export")),
        ):
            response = app.test_client().post("/api/accounts/999/exports", json={"confirm": True})
            self.assertEqual(response.status_code, 202)
            self.assertTrue(wake.is_set())
            jobs.run_queue("export", stopped)
        self.assertEqual(polls, ["export", "export"])
        self.assertFalse(wake.is_set())
