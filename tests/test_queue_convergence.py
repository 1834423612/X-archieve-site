import tempfile
from unittest import TestCase
from unittest.mock import patch

import psycopg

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

    def test_public_page_uses_a_bounded_number_of_network_syncs(self):
        if not psycopg.Pipeline.is_supported():
            self.skipTest("libpq lacks pipelines")
        self.timeline("sample", headRoute="replies", profileRoute="replies")
        job = jobs.claim(self.db, lane="source")
        items = [{"id": str(301+i), "text": "example", "author": {"id": "9"}} for i in range(20)]
        with patch("worker.jobs.anchored_page", return_value=(items, "next", "replies")), tempfile.TemporaryFile() as log:
            self.db.pgconn.trace(log.fileno())
            try:
                with self.db.pipeline():
                    jobs.process(self.db, job)
            finally:
                self.db.pgconn.untrace()
            log.seek(0)
            barriers = sum(b"\tReadyForQuery" in line or b"\tFlush" in line for line in log)
        self.assertEqual(self.db.execute("SELECT count(*) n FROM posts").fetchone()["n"], 20)
        self.assertLessEqual(barriers, 7)

    def test_failed_page_in_pipeline_does_not_commit_posts_cursor_or_release(self):
        if not psycopg.Pipeline.is_supported():
            self.skipTest("libpq lacks pipelines")
        self.timeline("sample", headRoute="replies", profileRoute="replies")
        job = jobs.claim(self.db, lane="source")
        self.db.execute("ALTER TABLE captured_items ADD CHECK (ordinal < 1)")
        items = [{"id": str(301 + i), "text": "example", "author": {"id": "9"}} for i in range(2)]
        with (
            self.assertRaises(psycopg.errors.CheckViolation),
            self.db.transaction(),
            patch("worker.jobs.anchored_page", return_value=(items, "next", "replies")),
            self.db.pipeline(),
        ):
            jobs.process(self.db, job)
        self.assertIsNone(self.db.execute("SELECT 1 FROM source_progress").fetchone())
        self.assertIsNone(self.db.execute("SELECT 1 FROM posts").fetchone())
        self.assertEqual(self.row("sample")["state"], "leased")

    def test_public_status_reuses_pipeline_and_rechecks_after_network(self):
        if not psycopg.Pipeline.is_supported():
            self.skipTest("libpq lacks pipelines")
        queue(self.db, "status", "single", {"source": "fxembed", "id": "21"})
        job = jobs.claim(self.db, lane="source")
        post = {"id": "21", "text": "verified root", "author": {"id": "9", "screen_name": "folio"}}
        with patch("worker.sources.request_json", return_value={
            "status": post, "replies": [],
        }), tempfile.TemporaryFile() as log:
            self.db.pgconn.trace(log.fileno())
            try:
                with self.db.pipeline():
                    jobs.process(self.db, job)
            finally:
                self.db.pgconn.untrace()
            log.seek(0)
            barriers = sum(b"\tReadyForQuery" in line or b"\tFlush" in line for line in log)
        self.assertEqual(self.row("single")["state"], "succeeded")
        self.assertEqual(self.db.execute("SELECT count(*) n FROM posts").fetchone()["n"], 1)
        self.assertLessEqual(barriers, 8)

    def test_public_status_excluded_while_reading_never_reappears(self):
        queue(self.db, "status", "single", {"source": "fxembed", "id": "21"})
        job = jobs.claim(self.db, lane="source")

        def exclude(*args, **kwargs):
            self.db.execute("INSERT INTO exclusions(post_id) VALUES ('21')")
            return {"status": {"id": "21", "text": "removed", "author": {"id": "9"}}, "replies": []}

        with patch("worker.sources.request_json", side_effect=exclude), self.db.pipeline():
            jobs.process(self.db, job)
        self.assertIsNone(self.db.execute("SELECT 1 FROM posts").fetchone())
        self.assertIsNone(self.db.execute("SELECT 1 FROM source_progress").fetchone())

    def outage(self):
        self.timeline("held", headRoute="statuses", profileRoute="statuses", mediaSweepQueued=True)
        self.db.execute("""UPDATE jobs SET attempts=1,last_error_code='http_500',
                           created_at=now()-interval '2 hours',updated_at=now()-interval '30 minutes'""")
        self.db.execute("UPDATE targets SET head_ids=ARRAY['12','11']")
        self.db.execute("""INSERT INTO source_progress(scope,state,pages,cursor,seen,updated_at)
                           VALUES ('held:fxembed','in_progress',3,'unshared',ARRAY['unshared'],now()-interval '30 minutes')""")
        self.db.execute("""INSERT INTO timeline_health(source,route,pagination,level,retry_at)
                           VALUES ('official','statuses',true,3,now()+interval '3 minutes')""")

    def test_busy_public_route_does_not_pin_the_account_until_five_individual_failures(self):
        self.outage()
        before = self.row("held")
        progress = self.db.execute("SELECT * FROM source_progress").fetchone()
        jobs.schedule(self.db)
        jobs.schedule(self.db)
        old = self.row("held")
        self.assertTrue(old["payload"].get("backlog"))
        self.assertEqual(old["state"], "ready")
        for field in ("run_after", "lease_token", "attempts", "priority", "last_error_code"):
            self.assertEqual(old[field], before[field])
        self.assertEqual(progress, self.db.execute("SELECT * FROM source_progress").fetchone())
        t = self.db.execute("""SELECT state,last_success,next_sync-now() AS delay FROM targets""").fetchone()
        self.assertEqual((t["state"],t["last_success"]), ("waiting",None))
        self.assertTrue(0 < t["delay"].total_seconds() <= 120)
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.db.execute("UPDATE targets SET next_sync=now()")
        jobs.schedule(self.db)
        jobs.schedule(self.db)
        head = jobs.claim(self.db, lane="source")
        self.assertEqual(head["payload"]["anchors"], ["12", "11"])
        self.assertFalse(head["payload"].get("profileRoute"))
        self.assertNotEqual(head["job_id"], old["job_id"])
        self.assertEqual(self.db.execute("SELECT count(*) AS n FROM jobs").fetchone()["n"], 2)
        self.db.execute("DELETE FROM timeline_health")
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        jobs.release(self.db, head, "succeeded")
        resumed = jobs.claim(self.db, lane="source")
        self.assertEqual(resumed["job_id"],old["job_id"])
        self.assertEqual(resumed["attempts"],2)
        self.assertEqual(self.db.execute("SELECT cursor FROM source_progress").fetchone()["cursor"], "unshared")

    def test_idle_recovery_skips_a_single_miss_live_work_first_reads_and_visibility_holds(self):
        self.outage()
        for change in (
            "UPDATE timeline_health SET level=1",
            "UPDATE timeline_health SET retry_at=now()-interval '1 second'",
            "UPDATE timeline_health SET pagination=false",
            "UPDATE source_progress SET updated_at=now()",
            "UPDATE source_progress SET cursor=NULL,pages=0",
            "UPDATE jobs SET priority=40",
            "UPDATE jobs SET last_error_code='http_403'",
            "UPDATE jobs SET run_after=now()+interval '1 hour'",
            "UPDATE jobs SET state='leased',lease_owner='test',lease_until=now()+interval '1 minute'",
            "UPDATE jobs SET payload=payload||'{\"pool\":{\"next\":\"mine\"}}'::jsonb",
            "UPDATE jobs SET payload=payload||'{\"privateUid\":\"9\"}'::jsonb",
            "UPDATE jobs SET payload=payload||'{\"forceNext\":\"single\"}'::jsonb",
            "UPDATE jobs SET payload=payload||'{\"userId\":\"8\"}'::jsonb",
            "UPDATE targets SET state='paused'",
            "UPDATE targets SET user_id='33'",
            "UPDATE targets SET head_ids='{}'",
            ("INSERT INTO provider_cooldowns VALUES ('fxembed_pool',now()+interval '5 minutes'); "
             "INSERT INTO public_target_holds VALUES ('fxembed_pool','uid:9',now()+interval '5 minutes')"),
            "INSERT INTO provider_cooldowns VALUES ('fxembed',now()+interval '1 minute')",
        ):
            with self.subTest(change=change), self.db.transaction(force_rollback=True):
                self.db.execute(change)
                jobs.schedule(self.db)
                self.assertNotIn("backlog", self.row("held")["payload"])

    def test_due_timer_conflict_does_not_orphan_a_syncing_account(self):
        self.db.execute("""INSERT INTO targets(handle,source,state,next_sync)
                     VALUES ('timer1','fxembed','ready',now()), ('timer2','fxembed','ready',now())""")
        with patch("worker.jobs.uuid.uuid4") as new_id:
            new_id.return_value.hex = "same-run"
            jobs.schedule(self.db, maintenance=False, timers=[])
        self.assertEqual(self.row("same-run")["payload"]["handle"], "timer1")
        self.assertEqual(self.db.execute("SELECT state FROM targets WHERE handle='timer2'").fetchone()["state"], "ready")
        jobs.schedule(self.db, maintenance=False, timers=[])
        self.assertEqual(self.db.execute("SELECT state FROM targets WHERE handle='timer2'").fetchone()["state"], "syncing")
        self.assertEqual(self.db.execute("SELECT count(*) n FROM jobs WHERE payload->>'handle'='timer2'").fetchone()["n"], 1)

    def test_due_timer_writes_are_bounded_per_tick_in_arrival_order(self):
        self.db.execute("""INSERT INTO targets(handle,source,state,next_sync)
                     SELECT 'timer'||i,'fxembed','ready',now() - i * interval '1 second'
                     FROM generate_series(1,33) i""")
        timers = []
        with patch.object(self.db, "execute", wraps=self.db.execute) as queries:
            jobs.schedule(self.db, maintenance=False, timers=timers)
            self.assertLessEqual(queries.call_count, 5)
        rows = self.db.execute("""SELECT dedupe_key, priority, payload FROM jobs
                                   WHERE job_type='timeline' ORDER BY job_id""").fetchall()
        self.assertEqual([r["dedupe_key"] for r in rows], timers)
        self.assertEqual([r["payload"]["handle"] for r in rows], [f"timer{i}" for i in range(33, 1, -1)])
        self.assertTrue(all(r["priority"] == 100 and r["payload"]["scope"] == r["dedupe_key"] for r in rows))
        self.assertEqual(self.db.execute("SELECT state FROM targets WHERE handle='timer1'").fetchone()["state"], "ready")

    def test_ordinary_poll_does_not_repeat_writer_recovery_scans(self):
        self.outage()
        with patch.object(jobs.pending, "retire", wraps=jobs.pending.retire) as retired, \
             patch.object(jobs.public_recovery, "resume_checkpoints", wraps=jobs.public_recovery.resume_checkpoints) as resumed:
            jobs.schedule(self.db, maintenance=False)
            self.assertNotIn("backlog", self.row("held")["payload"])
            retired.assert_not_called()
            resumed.assert_not_called()
            jobs.schedule(self.db, maintenance=True)
            retired.assert_called_once()
            resumed.assert_called_once()
            self.assertTrue(self.row("held")["payload"]["backlog"])

    def test_same_author_with_another_foreground_or_deferred_walk_cannot_split_again(self):
        self.outage()
        for options in ({}, {"backlog": True, "deferredRoute": "statuses"}):
            with self.subTest(options=options), self.db.transaction(force_rollback=True):
                self.timeline("second", profileRoute="statuses", **options)
                jobs.schedule(self.db)
                self.assertNotIn("backlog", self.row("held")["payload"])

    def test_outage_media_dedup_uses_known_owner_across_handles_and_treats_unknowns_as_unrelated(self):
        self.outage()
        self.db.execute("UPDATE jobs SET payload=payload-'mediaSweepQueued'")
        self.timeline("anonymous", handle="old", anchorUserId=None, profileRoute="media")
        self.timeline("other", anchorUserId="18", profileRoute="media")
        for state, code, hours, duplicate in (
            ("succeeded", None, 7, False),
            ("succeeded", None, 5, True),
            ("ready", None, 7, True),
            ("paused", "manual_pause", 7, True),
        ):
            with self.subTest(state=state, hours=hours), self.db.transaction(force_rollback=True):
                self.timeline("prior", handle="previous", anchorUserId=None, userId="9", profileRoute="media")
                self.db.execute("""UPDATE jobs SET state=%s,last_error_code=%s,
                                 updated_at=now()-make_interval(hours=>%s) WHERE dedupe_key='prior'""",
                                (state, code, hours))
                jobs.schedule_healthy_media(self.db)
                jobs.schedule_healthy_media(self.db)
                self.assertEqual(self.row("held")["payload"].get("mediaSweepQueued", False), not duplicate)
                self.assertEqual(self.db.execute("SELECT count(*) n FROM jobs WHERE parent_job_id IS NOT NULL")
                                 .fetchone()["n"], int(not duplicate))

    def test_no_new_media_sweep_during_an_explicit_hold_or_login_review(self):
        self.outage()
        self.db.execute("UPDATE jobs SET payload=payload-'mediaSweepQueued'")
        for change in (
            ("INSERT INTO provider_cooldowns VALUES ('fxembed_pool',now()+interval '5 minutes'); "
             "INSERT INTO public_target_holds VALUES ('fxembed_pool','uid:9',now()+interval '5 minutes')"),
            "UPDATE jobs SET payload=payload||'{\"requiresLogin\":true}'::jsonb",
            "UPDATE jobs SET payload=payload||'{\"publicReview\":{}}'::jsonb",
            "UPDATE jobs SET payload=payload||'{\"userId\":\"99\"}'::jsonb",
        ):
            with self.subTest(change=change), self.db.transaction(force_rollback=True):
                self.db.execute(change)
                jobs.schedule_healthy_media(self.db)
                self.assertIsNone(self.db.execute("SELECT FROM jobs WHERE parent_job_id IS NOT NULL").fetchone())

    def test_overdue_history_gives_the_head_its_normal_sync_interval(self):
        self.outage()
        self.db.execute("UPDATE jobs SET created_at=now()-interval '30 minutes'")
        with patch.dict("os.environ", ARCHIVE_SYNC_SECONDS="3600"):
            jobs.schedule(self.db)
            self.assertEqual(self.db.execute("SELECT extract(epoch from next_sync-now()) AS n FROM targets").fetchone()["n"], 1800)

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

    def test_once_only_deferred_head_records_success_without_resetting_its_timer(self):
        self.db.execute("""UPDATE targets SET state='waiting',capture_policy='{"scheduled":false}',
                            next_sync=now()-interval '1 hour',head_ids=ARRAY['12']""")
        self.timeline("held", headRoute="replies", profileRoute="replies", listedStatuses=True,
                      backlog=True, deferredRoute="replies")
        self.db.execute("""INSERT INTO source_progress(scope,state,pages,cursor)
                          VALUES ('held:fxembed','in_progress',2,'saved')""")
        for skip in ("partial", "sweep", "newer", "disabled", "scheduled", "changed_owner", "unlisted", None):
            with self.subTest(skip=skip), self.db.transaction(force_rollback=True):
                job = jobs.claim(self.db, lane="source")
                if skip == "unlisted":
                    job["payload"].pop("listedStatuses")
                if skip == "sweep":
                    job["payload"]["recoveryRoute"] = "replies"
                if skip == "newer":
                    self.timeline("manual", recent=True, anchors=["12"])
                if skip == "scheduled":
                    self.db.execute("UPDATE targets SET capture_policy='{}'")
                if skip == "disabled":
                    self.db.execute("UPDATE targets SET state='disabled'")
                if skip == "changed_owner":
                    self.db.execute("UPDATE targets SET user_id='19'")
                jobs.release(self.db, job, "succeeded", partial=skip == "partial")
                result = self.db.execute(
                    "SELECT last_success IS NOT NULL ok, next_sync<now() retained FROM targets"
                ).fetchone()
                self.assertEqual(result, {"ok": skip is None, "retained": True})
                if skip is None:
                    jobs.schedule(self.db)
                    self.assertEqual(self.db.execute("SELECT count(*) n FROM jobs").fetchone()["n"], 1)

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

    def test_sweeps_share_one_history_read_and_keep_identity_across_handle_changes(self):
        job = self.timeline("request", profileRoute="replies")
        self.timeline("previous", profileRoute="statuses", recoveryRoute="statuses", backlog=True)
        self.db.execute("""UPDATE jobs SET payload=jsonb_set(payload,'{handle}','"renamed"'),state='succeeded'
                        WHERE dedupe_key='previous'""")
        self.timeline("other", anchorUserId="19", profileRoute="media")
        with patch.object(self.db, "execute", wraps=self.db.execute) as sql:
            jobs.schedule_sweeps(self.db, job, job["payload"])
        queries = [call.args[0] for call in sql.call_args_list
                   if str(call.args[0]).lstrip().upper().startswith(("SELECT", "WITH"))]
        self.assertLessEqual(len(queries), 1)
        self.assertEqual(self.db.execute("""SELECT dedupe_key FROM jobs
            WHERE dedupe_key LIKE 'request:sweep:%'""").fetchall(), [{"dedupe_key": "request:sweep:media"}])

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
