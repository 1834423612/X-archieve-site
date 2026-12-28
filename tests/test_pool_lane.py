"""Pool leases share public jobs, never their continuations or failed-attempt counters."""

from unittest import TestCase
from unittest.mock import patch

from worker import jobs, pool_client, sources
from worker.crawl import enqueue
from worker.database import connect
from worker.ingest import queue
from worker.media import UpstreamError

AUTHOR = {"id": "9", "screen_name": "folio"}
POST = {"id": "10", "text": "public", "author": AUTHOR}
REPLY = {**POST, "id": "11", "replying_to": {"status": "10"}}


class PoolLane(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.enterContext(patch("worker.pool_client.enabled", return_value=True))
        self.enterContext(patch("worker.pool_client._headers", return_value={"Authorization": "simulated"}))
        self.transport = self.enterContext(patch("worker.sources.request_json"))

    def take(self):
        task = jobs.claim(self.db, lane="pool")
        self.assertIsNotNone(task)
        task["_poolLease"] = True
        return task

    def status(self):
        queue(self.db, "status", "pool-test", {"source": "fxembed", "id": "10", "scope": "pool-test"})
        return self.take()

    def run_lease(self, task):
        with jobs.pool_scope(task):
            if task["job_type"] == "timeline":
                jobs.process_mirror(self.db, task, pool=True)
            else:
                jobs.process(self.db, task)

    def test_healthy_pool_processes_public_profile_and_owned_head_once(self):
        enqueue(self.db, [("handle", "folio")])
        jobs.schedule(self.db)
        unrelated = {"id": "700", "text": "other", "author": {"id": "52", "screen_name": "someone"}}
        self.transport.side_effect = [
            {"user": AUTHOR},
            {"results": [POST, unrelated], "cursor": {"bottom": "do-not-forward"}},
        ]
        first = self.take()
        self.run_lease(first)
        second = self.take()
        self.assertEqual(first["job_id"], second["job_id"])
        self.run_lease(second)
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.assertEqual([c.args[0] for c in self.transport.call_args_list], [
            pool_client.ORIGIN + "/2/profile/folio",
            pool_client.ORIGIN + "/2/profile/id:9/statuses",
        ])
        self.assertEqual(self.db.execute("select post_id from posts").fetchall(), [{"post_id": "10"}])
        self.assertFalse(self.db.execute("select * from public_mirror_progress").fetchall())
        self.assertFalse(self.db.execute("select * from source_progress where cursor is not null").fetchall())
        next_job = jobs.claim(self.db, lane="source")
        self.assertEqual((next_job["job_id"], next_job["attempts"]), (first["job_id"], 1))
        self.assertEqual(next_job["payload"]["pool"]["added"], 1)

    def test_complete_public_conversation_does_not_need_an_anonymous_lookup(self):
        self.transport.return_value = {"status": {**POST, "replies": 1}, "replies": [REPLY]}
        self.run_lease(self.status())
        self.assertTrue(self.db.execute("select 1 from jobs where state='succeeded'").fetchone())
        self.assertEqual(self.transport.call_count, 1)
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.assertIsNone(jobs.claim(self.db, lane="pool"))

    def test_partial_status_continues_once_without_copying_a_pool_token_or_reingesting_replies(self):
        self.transport.return_value = {
            "status": {**POST, "replies": 2}, "replies": [REPLY], "cursor": {"bottom": "discard"},
        }
        task = self.status()
        self.run_lease(task)
        scope = "pool-test:fxembed"
        partial = self.db.execute(
            "select reply_count,cursor,reply_state from source_progress where scope=%s", (scope,)
        ).fetchone()
        self.assertEqual(partial, {"reply_count": 1, "cursor": None, "reply_state": "partial"})
        self.db.execute("update jobs set run_after=now()")
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        resume = jobs.claim(self.db, lane="source")
        self.assertEqual(resume["job_id"], task["job_id"])
        self.transport.return_value = {
            "status": {**POST, "replies": 2}, "replies": [REPLY, {**REPLY, "id": "12"}],
        }
        self.run_lease(resume)
        self.assertFalse(self.transport.call_args.args[0].startswith(pool_client.ORIGIN))
        self.assertIsNone(self.transport.call_args.args[1].get("cursor"))
        final = self.db.execute(
            "select reply_count,reply_state from source_progress where scope=%s", (scope,)
        ).fetchone()
        self.assertEqual(final, {"reply_count": 2, "reply_state": "endpoint_exhausted"})

    def test_transient_failure_gives_job_back_without_any_charge_or_second_pool_call(self):
        task = self.status()
        jobs.handle_failure(self.db, task, UpstreamError(502))
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        normal = jobs.claim(self.db, lane="source")
        self.assertEqual(normal["attempts"], 1)
        self.assertTrue(normal["payload"]["pool"]["status"])
        self.assertEqual(normal["job_id"], task["job_id"])

    def test_refusal_does_not_trigger_switch_or_alter_account_status(self):
        task = self.status()
        jobs.handle_failure(self.db, task, UpstreamError(403))
        job = self.db.execute("select state,last_error_code from jobs where job_id=%s", (task["job_id"],)).fetchone()
        self.assertEqual(job, {"state": "paused", "last_error_code": "http_403"})
        self.assertFalse(self.db.execute("select 1 from remote_accounts").fetchone())
        self.assertIsNone(jobs.claim(self.db, lane="source"))

    def test_optional_call_marks_stage_and_is_not_repeated_by_active_workers(self):
        queue(self.db, "status", "fallback", {"source": "fxembed", "id": "10"})
        task = jobs.claim(self.db, lane="source")
        self.transport.side_effect = UpstreamError(502)
        with jobs.pool_scope(task, self.db):
            error = UpstreamError(500)
            error.provider = "fxembed"
            self.assertIsNone(sources._pool_page(error, "/2/status/10", {}))
            self.assertIsNone(sources._pool_page(error, "/2/status/10", {}))
            jobs.release(self.db, task, "ready")
        self.assertEqual(self.transport.call_count, 1)
        self.assertIsNone(jobs.claim(self.db, lane="pool"))

    def test_enabled_pool_schedules_two_independent_readers(self):
        self.assertEqual(jobs.queue_lanes().count("pool"), 2)
        with patch("worker.pool_client.enabled", return_value=False):
            self.assertNotIn("pool", jobs.queue_lanes())

    def test_server_wait_is_a_pool_cooldown_and_also_holds_same_job_on_other_sources(self):
        task = self.status()
        jobs.handle_failure(self.db, task, UpstreamError(429, 125))
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        queue(self.db, "status", "unrelated", {"source": "fxembed", "id": "15"})
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.assertEqual(jobs.claim(self.db, lane="source")["payload"]["id"], "15")
        self.assertTrue(self.db.execute(
            "select 1 from provider_cooldowns where provider='fxembed_pool' and retry_at>=now()+interval '125s'"
        ).fetchone())
