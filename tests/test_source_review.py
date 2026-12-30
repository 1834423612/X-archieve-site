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

    def new_profile(self):
        from worker.crawl import enqueue

        self.enterContext(patch.dict("os.environ", {"FXEMBED_SECONDARY_ORIGIN": ""}))
        enqueue(self.db, [("handle", "folio")])
        return self.db.execute("SELECT * FROM jobs WHERE job_type='timeline'").fetchone()

    def fail_profile(self, lane, error):
        job = self.take(lane)
        with patch("worker.sources.request_json", side_effect=error) as http, self.assertRaises(
            UpstreamError
        ) as caught, jobs.pool_scope(job):
            if lane == "source":
                jobs.process(self.db, job)
            else:
                jobs.process_mirror(self.db, job, pool=True)
        jobs.handle_failure(self.db, job, caught.exception)
        return http.call_count

    def test_unknown_first_account_can_be_verified_by_pool_after_four_official_misses(self):
        first = self.new_profile()
        self.assertEqual(self.fail_profile("source", UpstreamError(404)), 4)
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        task = self.take("pool")
        self.assertEqual((task["job_id"], task["priority"]), (first["job_id"], first["priority"]))
        self.assertNotIn("byHandle", task["payload"])
        with patch("worker.sources.request_json", return_value={"user": POST["author"]}), jobs.pool_scope(task):
            jobs.process_mirror(self.db, task, pool=True)
        self.assertEqual(self.db.execute("SELECT user_id FROM targets").fetchone()["user_id"], "9")
        next_job = self.take("pool")
        self.assertNotIn("publicReview", next_job["payload"])
        with patch("worker.sources.request_json", return_value={"results": [POST]}), jobs.pool_scope(next_job):
            jobs.process_mirror(self.db, next_job, pool=True)
        self.assertTrue(self.db.execute("SELECT 1 FROM posts WHERE post_id='21'").fetchone())

    def test_two_independent_profile_misses_stop_in_either_order_without_suspension(self):
        for a, b in (("source", "pool"), ("pool", "source")):
            with self.subTest(start=a), self.db.transaction(force_rollback=True):
                first = self.new_profile()
                self.fail_profile(a, UpstreamError(404))
                self.assertIsNone(jobs.claim(self.db, lane=a))
                self.fail_profile(b, UpstreamError(404))
                jobs.schedule(self.db)
                row = self.db.execute("SELECT state,last_error_code FROM jobs WHERE job_id=%s", (first["job_id"],)).fetchone()
                self.assertEqual(row, {"state": "paused", "last_error_code": "sources_missing"})
                self.assertIsNone(self.db.execute("SELECT 1 FROM remote_accounts").fetchone())
                self.assertIsNone(jobs.claim(self.db, lane="pool"))
                self.assertIsNone(jobs.claim(self.db, lane="source"))

    def test_missing_profile_queue_explains_peer_check_then_stops_until_manual_retry(self):
        from worker.crawl import dashboard, retry_job

        job = self.new_profile()
        self.fail_profile("source", UpstreamError(404))
        row = dashboard(self.db, {"filter": "first"})["jobs"][0]
        self.assertEqual((row["queueStage"], row["missingSources"]), ("checking", ["official"]))
        self.assertNotIn("reviewSources", row)
        self.fail_profile("pool", UpstreamError(404))
        row = dashboard(self.db, {"filter": "paused"})["jobs"][0]
        self.assertEqual((row["error"], row["missingSources"]), ("sources_missing", ["official", "pool"]))
        self.assertTrue(retry_job(self.db, job["job_id"]))
        j = self.take("source")
        self.assertIsNone(j["last_error_code"])
        self.assertNotIn("publicReview", j["payload"])

    def test_new_profile_explicit_wait_is_never_a_missing_review(self):
        self.new_profile()
        self.fail_profile("source", UpstreamError(404, 180))
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.assertIsNone(self.db.execute("SELECT 1 FROM jobs WHERE payload?'publicReview'").fetchone())

    def test_legacy_stopped_first_account_checks_an_unused_reader_only_with_clean_evidence(self):
        for blocked in (
            "manual_pause", "no_evidence", "held", "protected", "replaced", "pool_tried",
            "rerun", "anchor", "limited", "prior_progress", "clean",
        ):
            with self.subTest(reason=blocked), self.db.transaction(force_rollback=True):
                old = self.new_profile()
                j = self.take("source")
                jobs.release(self.db, j, "paused", error="manual_pause" if blocked == "manual_pause" else "http_404")
                if blocked != "no_evidence":
                    self.db.execute("""INSERT INTO queue_job_sources(
                        job_id,source,requests,failed,limited,saved_pages,added,last_at,last_route,last_status,last_ok)
                        VALUES (%s,'official',4,4,0,0,0,clock_timestamp(),'media',404,false)""", (j["job_id"],))
                if blocked == "held":
                    self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed',now()+interval '1 hour')")
                    self.db.execute("INSERT INTO public_target_holds VALUES ('fxembed','handle:folio',now()+interval '1 hour')")
                if blocked == "protected":
                    self.db.execute("INSERT INTO protected_authors(user_id,handle) VALUES ('9','folio')")
                if blocked == "replaced":
                    self.db.execute("UPDATE targets SET user_id='9'")
                if blocked == "pool_tried":
                    self.db.execute("UPDATE jobs SET payload=payload||'{\"pool\":{\"profile\":true}}'::jsonb")
                if blocked == "rerun":
                    self.db.execute("UPDATE jobs SET lease_token=lease_token+1")
                if blocked == "anchor":
                    self.db.execute("""UPDATE jobs SET payload=payload||'{"anchors":["123"]}'::jsonb""")
                if blocked == "limited":
                    self.db.execute("UPDATE queue_job_sources SET limited=1")
                if blocked == "prior_progress":
                    self.db.execute("""INSERT INTO source_progress(scope,state,pages)
                        SELECT (payload->>'scope')||':fxembed','in_progress',2 FROM jobs""")
                jobs.recover_scheduled_jobs(self.db)
                jobs.recover_scheduled_jobs(self.db)
                self.assertIsNone(jobs.claim(self.db, lane="source"))
                if blocked != "clean":
                    self.assertIsNone(jobs.claim(self.db, lane="pool"))
                    self.assertEqual(self.db.execute("SELECT state FROM targets").fetchone()["state"], "paused")
                else:
                    recovered = self.take("pool")
                    self.assertEqual((recovered["job_id"], recovered["attempts"]), (old["job_id"], 1))
                    self.assertEqual(self.db.execute("SELECT state FROM targets").fetchone()["state"], "syncing")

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

    def test_nested_private_quote_cannot_block_public_listing_or_leak_into_evidence(self):
        ticket = "p1." + "b" * 65
        hidden = {"id": "27", "reason": "protected", "author": {"id": "98", "protected": True},
                  "text": "HIDDEN", "media": {"all": [{"url": "secret"}]}}
        for outer, inner in (("quote", "quote"), ("quoted_tweet", "quote"),
                             ("quote", "quoted_tweet"), ("retweeted_tweet", "quote")):
            context = {**POST, "id": "26", inner: hidden}
            data = {"results": [{**POST, outer: context}, {**POST, "id": "28"}], "poolPage": ticket}
            info = {}
            with self.subTest(outer=outer, inner=inner), patch("worker.sources.request_json", return_value=data), \
                    sources.pool_primary():
                rows, token = sources.fetch_page("fxembed", "timeline", "id:9", None, secondary=True,
                                                 profile="statuses", listing_info=info)
                self.assertEqual(token, ticket)
                self.assertTrue(info["verified"])
                self.assertIn("28", [row["id"] for row in rows])
                child = next(r for r in rows if r["id"] == "26")
                self.assertEqual(child["quoteId"], "27")
                self.assertEqual(child["_quoteReason"], "protected")
                self.assertNotIn("HIDDEN", str(rows))
                self.assertNotIn("secret", str(rows))
                self.assertEqual(hidden["text"], "HIDDEN")

    def test_nested_quote_never_sanitizes_denied_subjects_aliases_or_unknown_fields(self):
        denied = {"id": "21", "reason": "protected"}
        for row in (
            {**POST, "quote": {**POST, "id": "26", "quote": denied}},
            {**POST, "quote": {**POST, "id": "26", "quote": {**denied, "id": "26"}}},
            {**POST, "quote": {**POST, "id": "26", "unknown": denied}},
            {**POST, "retweeted_tweet": {**denied, "id": "28"}},
            {**POST, "protected": True, "quote": {**POST, "id": "26", "quote": {**denied, "id": "29"}}},
        ):
            with patch("worker.sources.request_json", return_value={"results": [row]}), sources.pool_primary(), \
                    self.assertRaises(sources.SourceError):
                sources.fetch_page("fxembed", "timeline", "id:9", None, secondary=True, profile="statuses")

    def test_pool_list_with_restricted_quote_preserves_only_safe_public_parent(self):
        data = {"results": [{**POST, "quote": {
            "id": "27", "author": {"id": "98", "protected": True}, "text": "HIDDEN"
        }}]}
        with patch("worker.sources.request_json", return_value=data), sources.pool_primary():
            posts, _ = sources.fetch_page("fxembed", "timeline", "id:9", None, secondary=True, profile="statuses")
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]["quoteId"], "27")
        self.assertNotIn("HIDDEN", str(posts))
