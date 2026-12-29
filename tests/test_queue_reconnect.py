import threading
import unittest
from contextlib import contextmanager, nullcontext
from unittest.mock import patch

from psycopg import OperationalError
from psycopg.errors import ConnectionTimeout
from psycopg_pool import PoolTimeout

from worker import jobs
from worker.database import connect
from worker.ingest import queue
from worker.media import UpstreamError


class ReconnectTests(unittest.TestCase):
    def test_lost_claim_commit_releases_exact_lease_before_next_poll(self):
        @contextmanager
        def interrupted():
            with connect() as db:
                yield db
            raise ConnectionTimeout()

        for lane in ("source", "pool"):
            job = {"job_type": "timeline", "job_id": 9, "lease_token": 4, "lease_owner": "owner"}
            with (
                self.subTest(lane=lane),
                patch.object(jobs, "_pool_idle_until", 0),
                patch.object(jobs, "connect", interrupted),
                patch.object(jobs, "schedule"),
                patch.object(jobs, "_maintenance_due", return_value=False),
                patch.object(jobs, "claim", return_value=[job] if lane == "pool" else job),
                patch.object(jobs, "process_mirror") as run,
            ):
                with self.assertRaises(jobs.InterruptedLease) as lost:
                    jobs.tick(lane=lane, stopped=threading.Event())
                run.assert_not_called()
                self.assertIs(lost.exception.job, job)
                self.assertEqual(bool(job.get("_poolLease")), lane == "pool")

    def test_database_backoff_is_interruptible_bounded_and_resets_after_success(self):
        stopped = threading.Event()
        delays = []

        def wait(seconds):
            delays.append(seconds)
            if len(delays) == 8:
                stopped.set()

        outcomes = [
            ConnectionTimeout("private DSN"),
            PoolTimeout(),
            *[OperationalError() for _ in range(5)],
            True,
            PoolTimeout(),
        ]
        with (
            patch.object(stopped, "wait", side_effect=wait),
            patch("worker.jobs.tick", side_effect=outcomes),
            self.assertLogs("worker.jobs", level="WARNING") as logs,
        ):
            jobs.run_queue("download", stopped)
        self.assertEqual(delays, [1, 2, 4, 8, 16, 30, 30, 1])
        self.assertNotIn("private DSN", str(logs.output))

    def test_connection_during_processing_is_not_a_provider_error(self):
        with (
            patch("worker.jobs.connect"),
            patch("worker.jobs.claim", return_value={"job_id": 23}),
            patch("worker.jobs.process", side_effect=ConnectionTimeout()),
            patch("worker.jobs.handle_failure") as report,
            self.assertRaises(OperationalError),
        ):
            jobs.tick(lane="download")
        report.assert_not_called()

    def test_lease_recovery_retries_before_next_poll(self):
        stopped = threading.Event()
        recovery = []
        job = {"job_id": 12}

        def attempt(*args):
            recovery.append(args)
            if len(recovery) == 1:
                raise PoolTimeout()
            stopped.set()

        with (
            patch("worker.jobs.tick", side_effect=jobs.InterruptedLease(job, None)) as tick,
            patch("worker.jobs.recover_lease", side_effect=attempt),
            patch.object(stopped, "wait"),
            self.assertLogs("worker.jobs", level="WARNING"),
        ):
            jobs.run_queue("source", stopped)
        self.assertEqual(recovery, [(job, None), (job, None)])
        tick.assert_called_once()


class LeaseRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        queue(self.db, "status", "thread", {"id": "42", "source": "fxembed", "scope": "thread"})
        self.db.execute(
            """INSERT INTO source_progress(scope,state,cursor,pages) VALUES ('thread:fxembed','in_progress','old',4)"""
        )
        self.job = jobs.claim(self.db)
        self.enterContext(patch("worker.jobs.connect", return_value=nullcontext(self.db)))

    def current(self):
        return self.db.execute("SELECT * FROM jobs WHERE dedupe_key='thread'").fetchone()

    def test_restore_lease_keeps_cursor_and_retry_budget(self):
        jobs.recover_lease(self.job, None)
        row = self.current()
        self.assertEqual((row["state"], row["attempts"], row["last_error_code"]), ("ready", 0, None))
        self.assertEqual(
            self.db.execute("SELECT cursor,pages FROM source_progress").fetchone(),
            {"cursor": "old", "pages": 4},
        )
        newer = jobs.claim(self.db)
        jobs.recover_lease(self.job, None)
        self.assertEqual(self.current()["lease_owner"], newer["lease_owner"])
        jobs.release(self.db, newer, "succeeded")
        jobs.recover_lease(newer, None)
        self.assertEqual(self.current()["state"], "succeeded")

    def test_real_http_cooldown_survives_reconnect(self):
        jobs.recover_lease(self.job, UpstreamError(429, 123))
        self.assertEqual(self.current()["last_error_code"], "http_429")
        self.assertIsNotNone(
            self.db.execute(
                "SELECT FROM provider_cooldowns WHERE retry_at>=now()+interval '123 seconds'"
            ).fetchone()
        )
