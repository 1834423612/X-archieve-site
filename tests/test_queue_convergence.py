from unittest import TestCase
from unittest.mock import patch

from worker import jobs
from worker.database import connect
from worker.ingest import queue
from worker.media import UpstreamError


class TimelineConvergence(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.enterContext(patch.dict("os.environ", {"FXEMBED_SECONDARY_ORIGIN": ""}))
        self.db.execute(
            """INSERT INTO targets(handle,source,state,user_id)
               VALUES ('folio','fxembed','syncing','9')"""
        )

    def timeline(self, scope, **options):
        payload = {
            "handle": "folio",
            "anchorUserId": "9",
            "source": "fxembed",
            "scope": scope,
            **options,
        }
        queue(self.db, "timeline", scope, payload)
        return self.row(scope)

    def row(self, scope):
        return self.db.execute("SELECT * FROM jobs WHERE dedupe_key=%s", (scope,)).fetchone()

    def head_meets_history(self, cursor="token", **history):
        self.timeline("old", backlog=True, **{"profileRoute": "replies", **history})
        self.db.execute(
            """UPDATE jobs SET attempts=7,max_attempts=12,last_error_code='http_500',
                      run_after=now()+interval '2 hours' WHERE dedupe_key='old'"""
        )
        self.db.execute(
            """INSERT INTO source_progress(scope,state,pages,cursor)
               VALUES ('old:fxembed','partial_scan',8,%s)""",
            (cursor,),
        )
        old = self.row("old")
        self.timeline("new", headRoute="replies", recent=True, anchors=["10"])
        post = {"id": "20", "text": "new", "author": {"id": "9", "screen_name": "folio"}}
        with patch(
            "worker.sources.request_json",
            return_value={"results": [post], "cursor": {"bottom": "token"}},
        ):
            jobs.process(self.db, jobs.claim(self.db, lane="source"))
        self.assertEqual(self.row("old"), old)
        self.assertEqual(
            self.db.execute(
                "SELECT cursor FROM source_progress WHERE scope='old:fxembed'"
            ).fetchone()["cursor"],
            cursor,
        )
        self.assertIsNotNone(self.db.execute("SELECT FROM posts WHERE post_id='20'").fetchone())
        return self.row("new")["state"]

    def test_incremental_head_joins_existing_history_without_resetting_attempts(self):
        self.assertEqual(self.head_meets_history(), "succeeded")
        progress = self.db.execute(
            "SELECT * FROM source_progress WHERE scope='new:fxembed'"
        ).fetchone()
        self.assertEqual(progress["state"], "recent_scan")
        self.assertIsNone(progress["cursor"])
        self.assertIsNone(jobs.claim(self.db, lane="source"))

    def test_different_uid_cannot_own_this_cursor(self):
        self.assertEqual(self.head_meets_history(anchorUserId="8"), "ready")

    def test_different_route_cannot_own_this_cursor(self):
        self.assertEqual(self.head_meets_history(profileRoute="media"), "ready")

    def test_different_lookup_mode_cannot_own_this_cursor(self):
        self.assertEqual(self.head_meets_history(byHandle=True), "ready")

    def test_different_cursor_does_not_end_the_scan(self):
        self.assertEqual(self.head_meets_history("different"), "ready")

    def test_failed_first_page_has_one_budget_even_when_another_sync_is_due(self):
        self.timeline("first")
        self.db.execute("UPDATE jobs SET attempts=4")
        jobs.handle_failure(self.db, jobs.claim(self.db, lane="source"), UpstreamError(500))
        jobs.schedule(self.db)
        self.db.execute("UPDATE targets SET next_sync=now()")
        jobs.schedule(self.db)
        self.assertEqual(len(self.db.execute("SELECT FROM jobs").fetchall()), 1)
        first = self.row("first")
        self.assertEqual((first["attempts"], first["max_attempts"]), (5, 12))
        self.assertEqual(first["state"], "ready")
        self.assertFalse(first["payload"].get("backlog"))

    def test_old_worker_already_parked_first_page_only_blocks_until_it_finishes(self):
        self.timeline("old", backlog=True)
        self.db.execute(
            """UPDATE jobs SET attempts=6,max_attempts=12,last_error_code='http_500',
               run_after=now()+interval '1 hour'"""
        )
        self.db.execute(
            """INSERT INTO source_progress(scope,state,pages)
               VALUES ('old:fxembed','partial_scan',0)"""
        )
        self.db.execute("UPDATE targets SET state='waiting',next_sync=now()")
        jobs.schedule(self.db)
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.db.execute("UPDATE jobs SET state='succeeded' WHERE dedupe_key='old'")
        jobs.schedule(self.db)
        self.assertEqual(jobs.claim(self.db, lane="source")["payload"]["handle"], "folio")

    def test_active_history_on_alternate_route_already_covers_a_sweep(self):
        self.timeline("old", backlog=True, profileRoute="media")
        job = self.timeline("new", profileRoute="statuses")
        jobs.schedule_sweeps(self.db, job, job["payload"])
        self.assertIsNone(
            self.db.execute("SELECT FROM jobs WHERE payload ? 'recoveryRoute'").fetchone()
        )

    def test_new_heads_do_not_repeat_a_recent_sweep_or_override_a_manual_pause(self):
        def sweeps(key):
            job = self.timeline(key, profileRoute="statuses")
            jobs.schedule_sweeps(self.db, job, job["payload"])
            return len(
                self.db.execute("SELECT FROM jobs WHERE payload ? 'recoveryRoute'").fetchall()
            )

        self.assertEqual(sweeps("a"), 1)
        self.db.execute("UPDATE jobs SET state='succeeded'")
        self.assertEqual(sweeps("b"), 1)
        self.db.execute("UPDATE jobs SET state='succeeded',updated_at=now()-interval '1 day'")
        self.assertEqual(sweeps("c"), 2)
        self.db.execute(
            """UPDATE jobs SET state='paused',last_error_code='manual_pause',
               updated_at=now()-interval '1 day' WHERE payload ? 'recoveryRoute'"""
        )
        self.assertEqual(sweeps("d"), 2)

    def test_limited_mirror_yields_to_primary_after_global_cooldown(self):
        self.enterContext(
            patch.dict("os.environ", {"FXEMBED_SECONDARY_ORIGIN": "https://mirror.example.org"})
        )
        job = self.timeline("first")
        self.db.execute("UPDATE jobs SET attempts=2,last_error_code='http_500'")
        with patch("worker.jobs.fetch_page", side_effect=UpstreamError(429, 700)):
            jobs.process_mirror(self.db, jobs.claim(self.db, lane="mirror"))
        self.assertEqual(self.row("first")["payload"]["mirror"]["state"], "limited")
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.db.execute("DELETE FROM provider_cooldowns")
        self.assertIsNone(jobs.claim(self.db, lane="mirror"))
        primary = jobs.claim(self.db, lane="source")
        self.assertEqual(primary["job_id"], job["job_id"])
        self.assertEqual(primary["attempts"], 3)
