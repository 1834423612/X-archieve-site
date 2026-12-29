"""Offline regressions for public work that can continue without human input."""

from unittest import TestCase
from unittest.mock import patch

from worker import crawl, jobs
from worker.database import connect
from worker.ingest import queue
from worker.media import UpstreamError
from worker.remote_state import mark_protected


def post(pid, **extra):
    return {
        "id": pid,
        "author": {"id": "7", "screen_name": "sample"},
        "text": pid,
        **extra,
    }


class PublicRecovery(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.http = self.enterContext(patch("worker.sources.request_json"))

    def sweep(self, name="sample", uid="7", *, cursor="after", state="page_budget"):
        self.db.execute(
            """INSERT INTO targets(handle,source,user_id,state,next_sync)
            VALUES (%s,'fxembed',%s,'waiting',now()+interval '2 hours') ON CONFLICT DO NOTHING""",
            (name, uid),
        )
        queue(
            self.db,
            "timeline",
            name,
            {
                "handle": name,
                "scope": name,
                "source": "fxembed",
                "backlog": True,
                "anchorUserId": uid,
                "profileRoute": "media",
                "recoveryRoute": "media",
            },
        )
        if state:
            self.db.execute(
                "UPDATE jobs SET state='paused',last_error_code=%s WHERE dedupe_key=%s",
                (state, name),
            )
            self.db.execute(
                "INSERT INTO source_progress(scope,cursor,pages,state) VALUES (%s,%s,25,%s)",
                (name + ":fxembed", cursor, state),
            )

    def test_degraded_account_is_not_success_until_scheduled_full_coverage_recovers(
        self,
    ):
        crawl.enqueue(self.db, [("handle", "sample")])
        jobs.schedule(self.db)
        task = jobs.claim(self.db)
        self.http.side_effect = [
            {"user": post("8")["author"]},
            UpstreamError(500),
            UpstreamError(500),
            {"results": [post("8")]},
        ]
        jobs.process(self.db, task)
        self.assertIsNone(
            self.db.execute("SELECT last_success FROM targets").fetchone()[
                "last_success"
            ]
        )
        self.db.execute("UPDATE targets SET next_sync=now()")
        jobs.schedule(self.db)
        jobs.schedule(self.db)
        retry = jobs.claim(self.db)
        self.assertEqual(retry["payload"]["coverageCheck"], "media_only")
        self.http.side_effect = [{"results": [post("9"), post("8")]}, {"results": []}]
        jobs.process(self.db, retry)
        self.assertEqual(self.http.call_args.args[1]["with_replies"], "true")
        self.db.execute("UPDATE jobs SET run_after=now()")
        jobs.process(self.db, jobs.claim(self.db))
        self.assertIsNotNone(
            self.db.execute("SELECT last_success FROM targets").fetchone()[
                "last_success"
            ]
        )

    def job(self, key="sample"):
        return self.db.execute(
            "SELECT * FROM jobs WHERE dedupe_key=%s", (key,)
        ).fetchone()

    def process(self, data, key="sample"):
        self.db.execute("UPDATE jobs SET run_after=now() WHERE dedupe_key=%s", (key,))
        task = jobs.claim(self.db, lane="source")
        self.assertIsNotNone(task)
        self.assertEqual(task["dedupe_key"], key)
        self.http.return_value = data
        jobs.process(self.db, task)

    @patch("worker.pool_client.enabled", return_value=True)
    def test_due_public_sweep_resumes_in_pool_when_official_is_cooling(self, _):
        self.sweep()
        self.db.execute("UPDATE jobs SET updated_at=now()-interval '2 hours'")
        self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed', now()+interval '1 hour')")
        jobs.schedule(self.db)
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        task = jobs.claim(self.db, lane="pool")
        self.assertIsNotNone(task)
        self.assertEqual(task["payload"]["profileRoute"], "media")
        self.assertEqual(self.db.execute("SELECT cursor FROM source_progress").fetchone()["cursor"], "after")

    def test_existing_budget_pauses_resume_at_same_cursor_only_for_active_public_targets(
        self,
    ):
        self.sweep()
        self.sweep("paused", "8", state="manual_pause")
        self.sweep("disabled", "9")
        self.sweep("changed", "10")
        self.sweep("locked", "11")
        self.sweep("invalid", "12", state="ValueError")
        self.sweep("no_cursor", "13", cursor=None)
        self.db.execute("UPDATE targets SET state='disabled' WHERE handle='disabled'")
        self.db.execute("UPDATE targets SET user_id='17' WHERE handle='changed'")
        mark_protected(self.db, "11", "locked")
        self.db.execute(
            "INSERT INTO provider_cooldowns VALUES ('fxembed', now()+interval '1 hour')"
        )
        jobs.schedule(self.db)
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.db.execute("DELETE FROM provider_cooldowns")
        jobs.schedule(self.db)
        jobs.schedule(self.db)
        self.assertEqual(
            self.db.execute(
                "SELECT dedupe_key FROM jobs WHERE state='ready'"
            ).fetchall(),
            [{"dedupe_key": "sample"}],
        )
        self.process({"results": [post("8")]})
        self.assertTrue(self.http.call_args.args[0].endswith("/id:7/media"))
        self.assertEqual(self.http.call_args.args[1]["cursor"], "after")
        self.assertEqual(self.job()["state"], "succeeded")
        self.assertEqual(
            self.db.execute("SELECT count(*) AS n FROM jobs").fetchone()["n"], 7
        )

    def test_new_sweeps_do_not_need_manual_intervention_at_each_page_budget(self):
        self.sweep(state=None)
        with patch.dict("os.environ", {"ARCHIVE_PAGES_PER_RUN": "1"}):
            self.process({"results": [post("8")], "cursor": {"bottom": "further"}})
            self.assertEqual(self.job()["state"], "ready")
            self.assertEqual(self.job()["attempts"], 0)
            self.process({"results": [post("9")], "cursor": {"bottom": "last"}})
            self.assertEqual(self.http.call_args.args[1]["cursor"], "further")
            self.assertEqual(self.job()["state"], "ready")
            self.process({"results": [post("10")]})
        self.assertEqual(self.http.call_args.args[1]["cursor"], "last")
        self.assertEqual(self.job()["state"], "succeeded")

    def test_status_page_limit_continues_and_manual_pause_stays_stopped(self):
        crawl.enqueue(self.db, [("status", "70")])
        key = self.db.execute("SELECT dedupe_key FROM jobs").fetchone()["dedupe_key"]
        with patch.dict("os.environ", {"ARCHIVE_PAGES_PER_RUN": "1"}):
            self.process(
                {
                    "status": post("70", replies=2),
                    "replies": [post("71", replying_to={"status": "70"})],
                    "cursor": {"bottom": "further"},
                },
                key,
            )
        self.assertEqual(self.job(key)["state"], "ready")
        self.assertTrue(crawl.pause_job(self.db, self.job(key)["job_id"]))
        jobs.schedule(self.db)
        self.assertEqual(self.job(key)["last_error_code"], "manual_pause")

    def test_stalled_sweep_gets_one_recovery_try_without_a_runaway_loop(self):
        self.sweep(state="repeated_cursor")
        self.db.execute("UPDATE jobs SET updated_at=now()-interval '2 days'")
        jobs.schedule(self.db)
        self.assertEqual(self.job()["state"], "ready")
        self.process({"results": [post("9")], "cursor": {"bottom": "after"}})
        self.assertEqual(self.job()["state"], "paused")
        self.db.execute(
            "UPDATE jobs SET updated_at=now()-interval '2 days',run_after=now()"
        )
        jobs.schedule(self.db)
        self.assertEqual(self.job()["state"], "paused")
        self.assertEqual(self.http.call_count, 1)

    def resume_post(self, error):
        crawl.enqueue(self.db, [("status", "70")])
        key = self.db.execute("SELECT dedupe_key FROM jobs").fetchone()["dedupe_key"]
        self.process({
            "status": post("70", replies=2),
            "replies": [post("71", replying_to={"status": "70"})],
            "cursor": {"bottom": "saved"},
        }, key)
        self.db.execute(
            "UPDATE jobs SET state='paused', last_error_code=%s, run_after=now() WHERE dedupe_key=%s",
            (error, key),
        )
        jobs.schedule(self.db)
        self.assertEqual(self.job(key)["state"], "ready")
        self.http.reset_mock()
        return key

    def test_delayed_probe_rechecks_access_but_does_not_block_an_explicit_retry(self):
        key = self.resume_post("repeated_cursor")
        self.db.execute("""INSERT INTO targets(handle,source,user_id,state)
            VALUES ('sample','fxembed','7','disabled')""")
        data = {"replies": [post("72", replying_to={"status": "70"})]}
        self.process(data, key)
        self.http.assert_not_called()
        self.assertEqual(self.job(key)["last_error_code"], "reply_scope_changed")
        self.assertTrue(crawl.retry_job(self.db, self.job(key)["job_id"]))
        self.process(data, key)
        self.assertEqual(self.http.call_args.args[1]["cursor"], "saved")
        self.assertEqual(self.job(key)["state"], "succeeded")

    def test_resumed_page_budget_discards_inflight_replies_if_access_changes(self):
        key = self.resume_post("page_budget")

        def changed(*args, **kwargs):
            mark_protected(self.db, "7", "sample")
            return {"replies": [post("72", replying_to={"status": "70"})]}

        self.http.side_effect = changed
        self.process(None, key)
        self.assertEqual(self.job(key)["state"], "paused")
        self.assertIsNone(self.db.execute("SELECT FROM posts WHERE post_id='72'").fetchone())
        self.assertEqual(
            self.db.execute("SELECT cursor, direct_reply_ids FROM source_progress").fetchone(),
            {"cursor": "saved", "direct_reply_ids": ["71"]},
        )

    def test_resumed_timeline_obeys_new_protection(self):
        self.sweep()
        jobs.schedule(self.db)
        mark_protected(self.db, "7", "sample")
        self.process({"results": [post("8")]})
        self.http.assert_not_called()
        self.assertEqual(self.job()["state"], "paused")
        self.assertEqual(self.db.execute("SELECT cursor FROM source_progress").fetchone()["cursor"], "after")

    def test_resumed_mirror_disallows_a_newly_protected_account_before_commit(self):
        self.sweep()
        jobs.schedule(self.db)
        self.db.execute("UPDATE jobs SET run_after=now()")
        task = jobs.claim(self.db, lane="source")

        def changed(*args, **kwargs):
            mark_protected(self.db, "7", "sample")
            return {"results": [post("8")]}

        self.http.side_effect = changed
        with patch("worker.sources.secondary_origin", return_value="https://example.invalid"):
            jobs.process_mirror(self.db, task)
        self.assertEqual(self.job()["state"], "paused")
        self.assertIsNone(self.db.execute("SELECT FROM posts WHERE post_id='8'").fetchone())
