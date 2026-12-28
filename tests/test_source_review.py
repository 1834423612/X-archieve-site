"""Public failover in the same PostgreSQL row, using simulated provider responses."""
import json
from datetime import UTC, datetime, timedelta
from unittest import TestCase
from unittest.mock import patch

from worker import jobs, provider_limit, sources
from worker.database import connect
from worker.ingest import queue
from worker.media import UpstreamError

MIRROR = "https://mirror.example.org"
POST = {"id": "21", "text": "public", "author": {"id": "9", "screen_name": "folio"}}


def ambiguous():
    exc = UpstreamError(403)
    exc.generic_forbidden = True
    return exc


class SourceReview(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.enterContext(patch.dict("os.environ", {"FXEMBED_SECONDARY_ORIGIN": MIRROR}))
        self.enterContext(patch("worker.pool_client.enabled", return_value=True))
        self.enterContext(patch("worker.pool_client._headers", return_value={"Authorization": "simulated"}))

    def start(self, lane="source"):
        queue(self.db, "status", "review", {"source": "fxembed", "id": "21"})
        return self.take(lane)

    def take(self, lane):
        j = jobs.claim(self.db, lane=lane)
        self.assertIsNotNone(j, lane)
        if lane == "pool":
            j["_poolLease"] = True
        return j

    def row(self):
        return self.db.execute("SELECT * FROM jobs WHERE dedupe_key='review'").fetchone()

    def test_failed_pool_does_not_consume_the_unused_mirror_turn(self):
        old = self.start()
        jobs.handle_failure(self.db, old, UpstreamError(500))
        deadline = self.row()["run_after"]
        borrowed = self.take("pool")
        jobs.handle_failure(self.db, borrowed, UpstreamError(502))
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        last = self.take("mirror")
        self.assertEqual(last["run_after"], deadline)
        with self.assertRaises(jobs.LostLease):
            jobs.handle_failure(self.db, borrowed, UpstreamError(503))
        jobs.handle_failure(self.db, last, TimeoutError())
        for lane in ("pool", "source", "mirror"):
            self.assertIsNone(jobs.claim(self.db, lane=lane))

    def test_pool_nested_denial_drops_response_without_pausing_public_post(self):
        old = self.start("pool")
        with patch("worker.sources.request_json", return_value={
            "code": 200, "status": POST, "replies": [{"author": {"protected": True}}]
        }), self.assertRaises(sources.SourceError) as failure, jobs.pool_scope(old):
            jobs.process(self.db, old)
        jobs.handle_failure(self.db, old, failure.exception)
        self.assertFalse(self.db.execute("SELECT FROM posts").fetchone())
        self.assertFalse(self.db.execute("SELECT FROM provider_cooldowns").fetchone())
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.assertEqual(self.take("source")["job_id"], old["job_id"])

    def test_pool_focal_protected_is_not_a_public_outage(self):
        old = self.start("pool")
        with patch("worker.sources.request_json", return_value={
            "code": 200, "status": {**POST, "author": {"id": "9", "protected": True}},
        }), self.assertRaises(sources.SourceError) as failure, jobs.pool_scope(old):
            jobs.process(self.db, old)
        jobs.handle_failure(self.db, old, failure.exception)
        self.assertEqual(self.row()["state"], "paused")
        self.assertEqual(self.row()["last_error_code"], "post_protected")
        self.assertEqual(self.row()["payload"].get("privateUid"), "9")
        self.assertFalse(self.db.execute("SELECT FROM posts").fetchone())

    def test_three_distinct_403s_are_required_before_stopping(self):
        first = self.start()
        jobs.handle_failure(self.db, first, ambiguous())
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        second = self.take("pool")
        jobs.handle_failure(self.db, second, ambiguous())
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        third = self.take("mirror")
        jobs.handle_failure(self.db, third, ambiguous())
        jobs.schedule(self.db)
        self.assertEqual(self.row()["state"], "paused")
        self.assertEqual(self.row()["last_error_code"], "sources_forbidden")
        self.assertFalse(self.db.execute("SELECT FROM remote_accounts").fetchone())

    def test_403_and_500_allow_last_provider_and_success_clears_evidence(self):
        first = self.start("pool")
        jobs.handle_failure(self.db, first, ambiguous())
        jobs.handle_failure(self.db, self.take("source"), UpstreamError(500))
        third = self.take("mirror")
        with patch("worker.sources.request_json", return_value={
            "code": 200, "status": POST, "replies": []
        }) as http, jobs.pool_scope(third):
            jobs.process(self.db, third)
        self.assertTrue(http.call_args.args[0].startswith(MIRROR))
        self.assertEqual(self.row()["state"], "succeeded")
        self.assertNotIn("publicReview", self.row()["payload"])

    def test_mixed_failures_get_a_bounded_retry_not_a_false_consensus(self):
        jobs.handle_failure(self.db, self.start(), ambiguous())
        jobs.handle_failure(self.db, self.take("pool"), UpstreamError(503))
        jobs.handle_failure(self.db, self.take("mirror"), ambiguous())
        self.assertEqual(self.row()["state"], "ready")
        self.assertGreater(self.row()["run_after"], self.row()["updated_at"])
        for lane in ("source", "mirror", "pool"):
            self.assertIsNone(jobs.claim(self.db, lane=lane))

    def test_only_unexplained_403_reaches_review_from_real_http_parser(self):
        with patch("worker.sources.urllib3.PoolManager") as client, patch("worker.sources.pace"):
            response = client.return_value.__enter__.return_value.request.return_value.__enter__.return_value
            for status, body, allowed in (
                (403, {}, True),
                (200, {"code": 403}, True),
                (403, {"reason": "blocked"}, False),
                (403, {"error": "unauthorized"}, False),
                (403, {"message": "Login required"}, False),
                (403, {"user": {"protected": True}}, False),
            ):
                response.status, response.headers = status, {}
                response.read.return_value = json.dumps(body).encode()
                with self.subTest(body=body), self.assertRaises((UpstreamError, sources.SourceError)) as failure:
                    sources.public_status("21", None, sources.Conversation(prefer_mirror=True))
                self.assertEqual(getattr(failure.exception, "generic_forbidden", False), allowed)

    def test_cross_provider_cooldown_must_not_be_copied_onto_the_job(self):
        old = self.start("mirror")
        until = datetime.now(UTC) + timedelta(seconds=600)
        self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed',%s)", (until,))
        blocked = provider_limit.Waiting(until, provider_limit.OFFICIAL)
        blocked.previous = UpstreamError(500)
        blocked.previous.provider = provider_limit.MIRROR
        jobs.handle_failure(self.db, old, blocked)
        self.assertEqual(self.take("pool")["job_id"], old["job_id"])

    def test_last_charged_attempt_still_gets_the_alternate_readers(self):
        queue(self.db, "status", "review", {"source": "fxembed", "id": "21"})
        self.db.execute("UPDATE jobs SET attempts=max_attempts-1")
        jobs.handle_failure(self.db, self.take("source"), ambiguous())
        jobs.handle_failure(self.db, self.take("mirror"), ambiguous())
        jobs.handle_failure(self.db, self.take("pool"), UpstreamError(500))
        self.assertEqual(self.row()["state"], "dead_letter")

    def test_expired_last_review_cannot_renew_itself_forever(self):
        queue(self.db, "status", "review", {"source": "fxembed", "id": "21"})
        self.db.execute("UPDATE jobs SET attempts=max_attempts-1")
        jobs.handle_failure(self.db, self.take("source"), ambiguous())
        self.db.execute("""UPDATE jobs SET payload=jsonb_set(payload,'{publicReview,until}','0')""")
        jobs.handle_failure(self.db, self.take("source"), ambiguous())
        self.assertEqual(self.row()["state"], "dead_letter")
        self.assertEqual(self.row()["last_error_code"], "source_unconfirmed")

    def test_review_precedes_fresh_work_and_does_not_lease_the_denied_provider(self):
        first = self.start("pool")
        self.db.execute("UPDATE jobs SET priority=150 WHERE job_id=%s", (first["job_id"],))
        jobs.handle_failure(self.db, first, ambiguous())
        queue(self.db, "status", "new", {"source": "fxembed", "id": "23"})
        self.assertEqual(self.take("source")["job_id"], first["job_id"])

    def test_review_success_on_pool_lets_its_own_second_page_continue_immediately(self):
        self.db.execute("INSERT INTO targets(handle,user_id,source,state) VALUES ('folio','9','fxembed','syncing')")
        queue(self.db, "timeline", "review", {
            "source": "fxembed", "anchorUserId": "9", "handle": "folio", "profileRoute": "statuses",
        })
        first = self.take("source")
        jobs.handle_failure(self.db, first, ambiguous())
        task = self.take("pool")
        ticket = "p1." + "q" * 66
        with patch("worker.sources.request_json", return_value={
            "code": 200, "results": [POST], "poolPage": ticket,
        }), jobs.pool_scope(task):
            jobs.process_mirror(self.db, task, pool=True)
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.assertEqual(self.take("pool")["payload"]["pool"]["next"], ticket)

    def test_mixed_conversation_is_minimized_before_public_and_pool_conversion(self):
        private = {
            "id": "22", "author": {"id": "99", "protected": True}, "text": "HIDDEN",
            "replying_to": {"status": "21"}, "media": {"all": [{"url": "secret"}]},
        }
        data = {"code": 200, "status": {**POST, "replies": 2}, "replies": [
            private, {**private, "id": "71", "replying_to": {"status": "68"}},
            {**POST, "id": "25", "replying_to": {"status": "21"}},
        ]}
        for lane in ("source", "pool"):
            with self.subTest(lane=lane), patch("worker.sources.request_json", return_value=data), jobs.pool_scope(
                {"job_type": "status", "_poolLease": lane == "pool", "payload": {}}
            ):
                conversation = sources.Conversation()
                posts, _ = sources.fetch_page("fxembed", "status", "21", None, conversation=conversation)
                self.assertEqual([row["id"] for row in posts], ["21", "25"])
                self.assertEqual(conversation.unavailable,
                                 [{"id": "22", "replyTo": "21", "_unavailable": True,
                                   "_unavailableReason": "protected"}])
                self.assertNotIn("HIDDEN", str(posts) + str(conversation))
                self.assertNotIn("secret", str(posts) + str(conversation))
                self.assertNotIn("22", conversation.replies)

    def test_pool_list_with_restricted_quote_preserves_only_safe_public_parent(self):
        data = {"results": [{**POST, "quote": {
            "id": "27", "author": {"id": "98", "protected": True}, "text": "HIDDEN"
        }}]}
        with patch("worker.sources.request_json", return_value=data), sources.pool_primary():
            posts, _ = sources.fetch_page("fxembed", "timeline", "id:9", None, secondary=True, profile="statuses")
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]["quoteId"], "27")
        self.assertNotIn("HIDDEN", str(posts))
