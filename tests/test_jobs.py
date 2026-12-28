import unittest
from unittest.mock import patch

from worker.database import connect
from worker.ingest import queue
from worker.jobs import LostLease, claim, handle_failure, process
from worker.media import UpstreamError


class JobTests(unittest.TestCase):
    def test_resume_expired_lease_before_backlog_without_overriding_manual_work(self):
        with connect() as db:
            for name in ("backlog", "interrupted", "manual"):
                queue(db, "timeline", "resume:" + name, {"handle": name, "source": "fxembed"})
            db.execute("""UPDATE jobs SET state='leased', lease_owner='lost', lease_token=7,
                lease_until=now()-interval '1 minute' WHERE payload->>'handle'='interrupted'""")
            db.execute("""UPDATE jobs SET payload=payload||'{"forceNext":"single"}'::jsonb
                WHERE payload->>'handle'='manual'""")
            self.assertEqual(claim(db, lane="source")["payload"]["handle"], "manual")
            resumed = claim(db, lane="source")
            self.assertEqual(resumed["payload"]["handle"], "interrupted")
            self.assertEqual(resumed["lease_token"], 8)
            self.assertNotEqual(resumed["lease_owner"], "lost")
            self.assertEqual(claim(db, lane="source")["payload"]["handle"], "backlog")
            self.assertIsNone(claim(db, lane="source"))
            db.rollback()

    def test_parallel_downloads_never_pick_a_source_job_or_delay_a_timeline(self):
        with connect() as db:
            queue(db, "timeline", "test:account", {"handle": "folio", "source": "fxembed"})
            self.assertIsNone(claim(db, lane="download"))
            queue(db, "download", "test:media", {"profile": "8"})
            self.assertEqual(claim(db, lane="source")["job_type"], "timeline")
            self.assertIsNone(claim(db, lane="source"))
            self.assertEqual(claim(db, lane="download")["job_type"], "download")
            self.assertIsNone(claim(db, lane="download"))
            db.rollback()

    def test_claim_pagination_cycle_pause_and_rollback(self):
        with connect() as db:
            queue(
                db,
                "timeline",
                "test:job",
                {"handle": "folio", "source": "fxembed", "scope": "test:folio"},
            )
            job = claim(db)
            with patch("worker.jobs.fetch_page", return_value=([], "next")):
                process(db, job)
            job = db.execute(
                "SELECT * FROM jobs WHERE job_type='timeline' AND dedupe_key='test:job'"
            ).fetchone()
            self.assertEqual(job["state"], "ready")
            db.execute("UPDATE jobs SET run_after=now() WHERE job_id=%s", (job["job_id"],))
            second = claim(db)
            self.assertGreater(second["lease_token"], 1)
            with self.assertRaises(LostLease):
                process(db, job)
            with patch("worker.jobs.fetch_page", return_value=([], "next")):
                process(db, second)
            self.assertEqual(
                db.execute("SELECT state FROM jobs WHERE job_id=%s", (job["job_id"],)).fetchone()[
                    "state"
                ],
                "paused",
            )
            db.rollback()

    def test_429_pauses_without_switching_providers(self):
        with connect() as db:
            queue(db, "status", "test:paused", {"id": "123", "source": "fxembed"})
            job = claim(db)
            handle_failure(db, job, UpstreamError(429, 120))
            row = db.execute(
                "SELECT state,payload,run_after>now() AS deferred FROM jobs WHERE job_id=%s",
                (job["job_id"],),
            ).fetchone()
            self.assertEqual(row["state"], "paused")
            self.assertEqual(row["payload"]["source"], "fxembed")
            self.assertTrue(row["deferred"])
            db.rollback()
