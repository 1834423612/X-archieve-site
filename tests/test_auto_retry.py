from unittest import TestCase
from unittest.mock import patch

from worker.crawl import control_target, dashboard, pause_job
from worker.database import connect
from worker.ingest import exclude, queue
from worker.jobs import claim, handle_failure, process, schedule
from worker.media import UpstreamError
from worker.sources import SourceError


class AutomaticRetry(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.enterContext(patch.dict("os.environ", {"ARCHIVE_ENABLE_PAID_FALLBACK": "0"}))

    def current(self, key="case"):
        return self.db.execute("SELECT * FROM jobs WHERE dedupe_key=%s", (key,)).fetchone()

    def target(self):
        return self.db.execute("SELECT * FROM targets WHERE handle='case'").fetchone()

    def timeline(self, name="case", **fields):
        self.db.execute(
            "INSERT INTO targets(handle,source,state,user_id) VALUES (%s,'fxembed','syncing',%s)",
            (name, fields.get("anchorUserId")),
        )
        queue(
            self.db,
            "timeline",
            name,
            {"scope": name, "handle": name, "source": "fxembed", **fields},
        )

    def take(self):
        self.db.execute("UPDATE jobs SET run_after=now() WHERE dedupe_key='case'")
        job = claim(self.db, lane="source")
        self.assertIsNotNone(job)
        self.assertEqual(job["dedupe_key"], "case")
        return job

    def test_fifth_500_preserves_checkpoint_and_keeps_incremental_sync_alive(self):
        self.timeline(anchorUserId="9", profileRoute="media", listedStatuses=True)
        self.db.execute("""INSERT INTO source_progress(scope,state,pages,cursor)
                        VALUES ('case:fxembed','in_progress',7,'next-7')""")
        for _ in range(5):
            handle_failure(self.db, self.take(), UpstreamError(500))
            schedule(self.db)
        job = self.current()
        self.assertEqual(job["state"], "ready")
        self.assertEqual(job["attempts"], 5)
        self.assertGreater(job["max_attempts"], 5)
        self.assertTrue(job["payload"]["backlog"])
        self.assertEqual(self.target()["state"], "waiting")
        self.assertIsNone(claim(self.db, lane="source"))
        self.assertGreaterEqual((job["run_after"] - job["updated_at"]).total_seconds(), 900)
        info = dashboard(self.db, {"filter": "retry"})
        self.assertEqual(info["retryCount"], 1)
        self.assertEqual(info["counts"]["all"], 1)
        self.assertEqual(info["jobs"][0]["error"], "http_500")
        self.assertEqual(info["jobs"][0]["pages"], 7)

        self.assertTrue(info["jobs"][0]["autoRetry"])
        self.assertNotIn("next-7", str(info))
        with patch("worker.sources.request_json", return_value={"results": []}) as upstream:
            process(self.db, self.take())
        self.assertEqual(upstream.call_args.args[1]["cursor"], "next-7")
        self.assertEqual(self.current()["state"], "succeeded")
        self.assertEqual(dashboard(self.db, {})["retryCount"], 0)

    def test_incomplete_profile_evidence_rechecks_slowly_without_marking_suspended(self):
        self.timeline()
        handle_failure(self.db, self.take(), SourceError("Unconfirmed", "profile_unconfirmed"))
        job = self.current()
        self.assertEqual(job["state"], "ready")
        self.assertEqual(job["last_error_code"], "profile_unconfirmed")
        self.assertGreaterEqual((job["run_after"] - job["updated_at"]).total_seconds(), 900)
        self.assertIsNone(self.db.execute("select 1 from remote_accounts").fetchone())

    def test_real_retry_hint_is_not_multiplied_by_the_job_attempt_counter(self):
        self.timeline()
        self.db.execute("UPDATE jobs SET attempts=4,max_attempts=12")
        handle_failure(self.db, self.take(), UpstreamError(429, 17))
        schedule(self.db)
        row = self.current()
        self.assertEqual(row["state"], "ready")
        self.assertAlmostEqual((row["run_after"] - row["updated_at"]).total_seconds(), 17, delta=1)
        self.assertIsNone(claim(self.db))
        self.db.execute("DELETE FROM provider_cooldowns")
        handle_failure(self.db, self.take(), UpstreamError(503, 12))
        row = self.current()
        self.assertAlmostEqual((row["run_after"] - row["updated_at"]).total_seconds(), 12, delta=1)

    def test_429_rejoins_queue_without_bypassing_cooldown_and_can_still_be_paused(self):
        self.timeline()
        handle_failure(self.db, self.take(), UpstreamError(429, 900))
        schedule(self.db)
        row = self.current()
        self.assertEqual(row["state"], "ready")
        self.assertEqual(self.target()["state"], "syncing")
        self.assertEqual(row["last_error_code"], "http_429")
        self.assertGreaterEqual((row["run_after"] - row["updated_at"]).total_seconds(), 900)
        self.db.execute("UPDATE jobs SET run_after=now()")
        self.assertIsNone(claim(self.db))
        self.assertTrue(pause_job(self.db, row["job_id"]))
        self.db.execute("DELETE FROM provider_cooldowns")
        schedule(self.db)
        self.assertIsNone(claim(self.db))
        self.assertEqual(self.target()["state"], "disabled")

    def test_existing_partial_and_dead_routes_resume_once_excluding_manual_or_permanent(
        self,
    ):
        for i, (name, reason, state, target) in enumerate(
            [
                ("partial", "http_500", "paused", "waiting"),
                ("sweep", "http_502", "dead_letter", "syncing"),
                ("unresolved", "http_503", "dead_letter", "dead_letter"),
                ("manual", "manual_pause", "paused", "disabled"),
                ("protected", "profile_protected", "paused", "paused"),
                ("removed", "http_404", "paused", "paused"),
                ("disabled", "http_500", "paused", "disabled"),
                ("terminal", "http_500", "dead_letter", "waiting"),
            ]
        ):
            self.timeline(
                name,
                backlog=target in ("waiting", "syncing", "disabled"),
                anchorUserId=str(100 + i),
            )
            self.db.execute(
                "UPDATE targets SET state=%s,next_sync=now()+interval '1 hour' WHERE handle=%s",
                (target, name),
            )
            self.db.execute(
                """UPDATE jobs SET state=%s,attempts=%s,max_attempts=%s,last_error_code=%s
                               WHERE dedupe_key=%s""",
                (
                    state,
                    12 if name == "terminal" else 5,
                    12 if name == "terminal" else 5,
                    reason,
                    name,
                ),
            )
        exclude(self.db, "123")
        queue(self.db, "status", "excluded", {"id": "123", "source": "fxembed"})
        queue(self.db, "window", "paid", {"handle": "sample", "source": "twitterapi"})
        self.db.execute("""UPDATE jobs SET state='dead_letter',attempts=5,last_error_code='http_500'
                           WHERE dedupe_key in ('excluded','paid')""")
        schedule(self.db)
        resumed = self.db.execute(
            "SELECT * FROM jobs WHERE state='ready' ORDER BY job_id"
        ).fetchall()
        self.assertEqual([r["dedupe_key"] for r in resumed], ["partial", "sweep", "unresolved"])
        self.assertTrue(all(r["attempts"] == 5 and r["max_attempts"] > 5 for r in resumed))
        self.assertEqual(
            self.db.execute("SELECT state FROM targets WHERE handle='unresolved'").fetchone()[
                "state"
            ],
            "syncing",
        )
        schedule(self.db)
        self.assertEqual(
            self.db.execute("SELECT * FROM jobs WHERE state='ready' ORDER BY job_id").fetchall(),
            resumed,
        )
        self.assertTrue(control_target(self.db, "partial", "pause"))
        schedule(self.db)
        self.assertEqual(self.current("partial")["last_error_code"], "manual_pause")

    def test_bounded_status_retries_leave_permanent_errors_and_other_lanes_alone(self):
        queue(self.db, "status", "case", {"id": "567", "source": "fxembed"})
        for _ in range(5):
            handle_failure(self.db, self.take(), UpstreamError(500))
            schedule(self.db)
        row = self.current()
        self.assertEqual(row["state"], "ready")
        self.assertTrue(5 < row["max_attempts"] <= 20)
        for _ in range(5, row["max_attempts"]):
            handle_failure(self.db, self.take(), UpstreamError(503))
            schedule(self.db)
        self.assertEqual(self.current()["state"], "dead_letter")
        self.assertIsNone(claim(self.db))

    def test_extended_attempts_keep_retry_after_and_stop_immediately_on_protection(
        self,
    ):
        self.timeline(anchorUserId="9", profileRoute="media", listedStatuses=True)
        self.db.execute("UPDATE jobs SET attempts=4")
        handle_failure(self.db, self.take(), UpstreamError(503, 5400))
        schedule(self.db)
        row = self.current()
        self.assertGreaterEqual((row["run_after"] - row["updated_at"]).total_seconds(), 5400)
        self.assertEqual(row["state"], "ready")
        self.db.execute("DELETE FROM provider_cooldowns")
        handle_failure(self.db, self.take(), UpstreamError(502))
        row = self.current()
        self.assertGreaterEqual((row["run_after"] - row["updated_at"]).total_seconds(), 1800)
        self.assertEqual(row["attempts"], 6)
        self.assertFalse(self.db.execute("SELECT * FROM provider_cooldowns").fetchall())
        handle_failure(self.db, self.take(), SourceError("Protected", "profile_protected"))
        schedule(self.db)
        self.assertEqual(self.current()["state"], "paused")
        self.assertEqual(self.current()["last_error_code"], "profile_protected")

    def test_replaced_targets_superseded_requests_and_excluded_anchors_stay_stopped(
        self,
    ):
        self.timeline("changed", anchorUserId="13", backlog=True)
        self.db.execute("UPDATE targets SET user_id='14' WHERE handle='changed'")
        self.timeline("anchor", anchorPostId="888", backlog=True)
        exclude(self.db, "888")
        queue(self.db, "status", "first", {"id": "556", "source": "fxembed"})
        self.db.execute(
            """UPDATE jobs SET attempts=5,state='dead_letter',last_error_code='http_500'"""
        )
        queue(self.db, "status", "next", {"id": "556", "source": "fxembed"})
        self.db.execute("UPDATE jobs SET state='succeeded' WHERE dedupe_key='next'")
        schedule(self.db)
        self.assertIsNone(claim(self.db))
        self.assertEqual(dashboard(self.db, {})["retryCount"], 0)

    def test_exhausted_initial_profile_lookup_keeps_next_periodic_check(self):
        self.timeline()
        for _ in range(16):
            handle_failure(self.db, self.take(), UpstreamError(500))
            schedule(self.db)
            if self.current()["state"] == "dead_letter":
                break
        self.assertGreater(self.current()["attempts"], 5)
        self.assertEqual(self.current()["state"], "dead_letter")
        self.assertEqual(self.target()["state"], "waiting")
        self.assertIsNone(self.target()["last_success"])
        self.assertIsNone(claim(self.db))
        self.db.execute("UPDATE targets SET next_sync=now()")
        schedule(self.db)
        self.assertEqual(claim(self.db)["payload"]["handle"], "case")

    def test_batch_retry_deadlines_are_spread_out_and_paginated_without_duplicates(self):
        self.db.execute("""INSERT INTO targets(handle,source,state,user_id,next_sync)
            SELECT 'bulk'||i,'fxembed','waiting',i::text,now()+interval '1 hour'
            FROM generate_series(1,180) i""")
        self.db.execute("""INSERT INTO jobs(job_type,dedupe_key,payload,state,attempts,last_error_code)
            SELECT 'timeline',handle,jsonb_build_object('scope',handle,'source','fxembed',
                     'handle',handle,'backlog',true,'anchorUserId',user_id),
                   CASE WHEN user_id::integer%2=1 THEN 'paused' ELSE 'dead_letter' END,5,'http_500'
            FROM targets""")
        schedule(self.db)
        self.assertIsNone(claim(self.db, lane="source"))
        pages = [dashboard(self.db, {"filter": "retry", "page": str(n)}) for n in range(1, 7)]
        rows = [row for page in pages for row in page["jobs"]]
        self.assertEqual(len(rows), 180)
        self.assertEqual(len({row["id"] for row in rows}), 180)
        self.assertTrue(all(page["retryCount"] == 180 and page["pages"] == 6 for page in pages))
        self.assertTrue(all(row["attempts"] == 5 and row["autoRetry"] for row in rows))
        self.assertEqual(len({row["runAfter"] for row in rows}), 60)
        self.assertTrue(control_target(self.db, "bulk1", "pause"))
        schedule(self.db)
        self.assertEqual(dashboard(self.db, {"filter": "retry"})["retryCount"], 179)
        self.assertEqual(self.current("bulk1")["state"], "paused")
