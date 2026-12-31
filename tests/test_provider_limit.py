import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from threading import Barrier, Event
from unittest import TestCase
from unittest.mock import call, patch

from worker import jobs, provider_limit, sources
from worker.database import connect
from worker.ingest import FIRST_CAPTURE, queue
from worker.media import UpstreamError


class HeaderWindows(TestCase):
    def setUp(self):
        self.enterContext(patch("worker.provider_limit.time.time", return_value=1_800_000_000.25))

    def test_resets_can_be_seconds_epoch_seconds_or_epoch_milliseconds(self):
        for prefix in ("X-Rate-Limit-", "X-RateLimit-", "RateLimit-"):
            for raw, seconds in (
                ("35", 35),
                ("1800000035", 35),
                ("1800000035600", 36),
                ("1799999999", 0),
            ):
                with self.subTest(prefix=prefix, raw=raw):
                    h = {prefix + "Remaining": "0", prefix + "Reset": raw}
                    self.assertEqual(provider_limit.header_delay(200, h), seconds)

    def test_only_exhausted_windows_trigger_pause_and_retry_after_can_extend_it(self):
        h = {
            "X-Rate-Limit-Remaining": "0",
            "X-Rate-Limit-Reset": "40",
            "X-Rate-Limit-24Hour-Remaining": "3300",
            "X-Rate-Limit-24Hour-Reset": "1800086400",
            "RateLimit-Remaining": "0",
            "RateLimit-Reset": "10",
            "Retry-After": "30",
        }
        self.assertEqual(provider_limit.header_delay(429, h), 40)
        self.assertEqual(provider_limit.header_delay(200, h), 40)
        h["Retry-After"] = "71"
        self.assertEqual(provider_limit.header_delay(503, h), 71)
        h["X-Rate-Limit-24Hour-Remaining"] = "0"
        self.assertEqual(provider_limit.header_delay(429, h), 86400)

    def test_unspecified_daily_or_positive_windows_are_not_evidence_of_exhaustion(self):
        h = {"X-Rate-Limit-24hour-Reset": "1800086400", "X-RateLimit-Reset": "42"}
        self.assertIsNone(provider_limit.header_delay(200, h))
        self.assertEqual(provider_limit.header_delay(429, h), 42)
        h["X-RateLimit-Remaining"] = "10"
        self.assertEqual(provider_limit.header_delay(429, h), 0)

    def test_pacing_uses_the_slowest_valid_positive_window(self):
        h = {
            "X-RateLimit-Remaining": "250",
            "X-RateLimit-Reset": "60",
            "X-Rate-Limit-24Hour-Remaining": "1000",
            "X-Rate-Limit-24Hour-Reset": "1800001500",
            "RateLimit-Remaining": "0",
            "RateLimit-Reset": "90",
        }
        self.assertEqual(provider_limit.budget_interval(h), 1.5)
        h["X-Rate-Limit-24Hour-Reset"] = "1799999999"
        self.assertEqual(provider_limit.budget_interval(h), 0.24)
        for value in ("-", "", "123456789123456789123456789123", "0", "NaN", None):
            with self.subTest(value=value):
                h["X-RateLimit-Remaining"] = value
                self.assertEqual(provider_limit.budget_interval(h), 0)


class ProviderLimit(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.enterContext(patch.dict("os.environ", {"FXEMBED_SECONDARY_ORIGIN": ""}))
        self.enterContext(patch("worker.provider_limit.connect", return_value=nullcontext(self.db)))
        self.enterContext(provider_limit.monitor())
        self.enterContext(patch("worker.sources._pause_until", 0))
        self.pace = self.enterContext(patch("worker.sources.pace"))
        self.gate = self.enterContext(patch("worker.provider_limit.official_gate"))
        self.gate.enter.return_value = 0
        factory = self.enterContext(patch("worker.sources.urllib3.PoolManager"))
        self.http = factory.return_value.__enter__.return_value.request
        self.response = self.http.return_value.__enter__.return_value
        self.respond()

    def respond(self, status=200, headers=None, body=None):
        self.response.status = status
        self.response.headers = headers or {}
        self.response.read.return_value = json.dumps(body or {"results": []}).encode()

    def send(self, host=sources.OFFICIAL):
        return sources.request_json(host + "/2/profile/folio", {}, {})

    def remaining(self, provider="fxembed"):
        row = self.db.execute(
            """SELECT extract(epoch FROM retry_at-clock_timestamp()) AS seconds
               FROM provider_cooldowns WHERE provider=%s""", (provider,)
        ).fetchone()
        return float(row["seconds"]) if row else 0

    def expire(self):
        self.db.execute("UPDATE provider_cooldowns SET retry_at=now()-interval '1 second'")

    def first(self, lane="source"):
        queue(self.db, "status", "first", {"id": "11", "source": "fxembed"}, priority=FIRST_CAPTURE)
        job = jobs.claim(self.db, lane=lane)
        self.assertIsNotNone(job)
        job["_poolLease"] = lane == "pool"
        return job

    @patch("worker.pool_client.enabled", return_value=True)
    def test_external_quota_hands_off_without_spending_first_capture(self, _):
        for status, headers, body in (
            (429, {}, {"code": 429}),
            (429, {}, ""),
            (429, {}, "Too Many Requests"),
            (200, {}, {"errors": [{"code": 88, "message": "Rate limit exceeded"}]}),
            (429, {"RateLimit-Remaining": "0", "RateLimit-Reset": "120"}, {}),
            (503, {}, "Error code: 1027"),
        ):
            with self.subTest(status=status, body=body), self.db.transaction(force_rollback=True):
                initial = self.first()
                self.respond(status, headers, body)
                if isinstance(body, str):
                    self.response.read.return_value = body.encode()
                with self.assertRaises(UpstreamError) as caught:
                    jobs.process(self.db, initial)
                jobs.handle_failure(self.db, initial, caught.exception)
                self.assertGreater(self.remaining(), 0)
                self.assertIsNone(jobs.claim(self.db, lane="source"))
                moved = jobs.claim(self.db, lane="pool")
                self.assertIsNotNone(moved)
                self.assertEqual((moved["job_id"], moved["priority"], moved["attempts"]),
                                 (initial["job_id"], FIRST_CAPTURE, 1))
                self.assertIsNone(self.db.execute("SELECT 1 FROM public_target_holds").fetchone())

    @patch("worker.pool_client.enabled", return_value=True)
    def test_explicit_wait_and_private_response_are_not_budget_handoffs(self, _):
        for headers, body in (
            ({"Retry-After": "80"}, {"code": 429}),
            ({}, {"code": 429, "retryAfter": 66}),
            ({}, {"code": 429, "errors": [{"code": 88, "retry_after": 65}]}),
            ({}, {"code": 429, "reason": "protected"}),
            ({}, {"code": 429, "message": "Login required"}),
            ({}, {"code": 429, "profile": {"protected": True}}),
        ):
            with self.subTest(body=body), self.db.transaction(force_rollback=True):
                initial = self.first()
                self.respond(429, headers, body)
                with self.assertRaises(UpstreamError) as caught:
                    jobs.process(self.db, initial)
                jobs.handle_failure(self.db, initial, caught.exception)
                self.assertIsNotNone(self.db.execute("SELECT 1 FROM public_target_holds").fetchone())
                self.assertIsNone(jobs.claim(self.db, lane="pool"))

    @patch("worker.pool_client.enabled", return_value=True)
    def test_cooling_pool_yields_head_and_can_reclaim_after_budget_reset(self, _):
        initial = self.first("pool")
        self.respond(429, body={"code": 429})
        with self.assertRaises(UpstreamError) as caught:
            self.send(sources.pool_client.ORIGIN)
        jobs.handle_failure(self.db, initial, caught.exception)
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        official = jobs.claim(self.db, lane="source")
        self.assertIsNotNone(official)
        self.assertEqual(official["priority"], FIRST_CAPTURE)
        self.expire()
        jobs.handle_failure(self.db, official, UpstreamError(503))
        moved = jobs.claim(self.db, lane="pool")
        self.assertIsNotNone(moved)
        self.assertEqual((moved["job_id"], moved["priority"]), (initial["job_id"], FIRST_CAPTURE))

    @patch("worker.pool_client.enabled", return_value=True)
    def test_pool_route_limit_hands_off_without_blocking_the_other_endpoints(self, _):
        from worker import public_sources

        first = self.first("pool")
        endpoint = sources.pool_client.ORIGIN + "/2/conversation/11"
        self.respond(429, headers={"Retry-After": "600", "X-Fx-Pool-Scope": "conversation"}, body={"code": 429})
        with self.assertRaises(UpstreamError) as caught:
            sources.request_json(endpoint, {}, {})
        self.assertTrue(caught.exception.limit_recorded)
        jobs.handle_failure(self.db, first, caught.exception)
        self.assertGreater(self.remaining("fxembed_pool:conversation"), 590)
        self.assertFalse(self.remaining("fxembed_pool"))
        self.assertIsNone(self.db.execute("SELECT 1 FROM public_target_holds").fetchone())
        self.assertNotIn("fxembed_pool", public_sources.available(self.db, "conversation"))
        self.assertIn("fxembed_pool", public_sources.available(self.db, "profile"))
        with self.assertRaises(provider_limit.Waiting):
            sources.request_json(endpoint, {}, {})
        self.assertEqual(self.http.call_count, 1)
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        moved = jobs.claim(self.db, lane="source")
        self.assertEqual((moved["job_id"], moved["priority"]), (first["job_id"], FIRST_CAPTURE))
        self.respond()
        self.send(sources.pool_client.ORIGIN)
        self.assertEqual(self.http.call_count, 2)
        self.expire()
        sources.request_json(endpoint, {}, {})
        self.assertEqual(self.http.call_count, 3)

    def test_last_successful_page_does_not_close_the_whole_pool(self):
        url = sources.pool_client.ORIGIN + "/2/profile/id:22/statuses"
        self.respond(headers={"retry-after": "86", "x-fx-pool-scope": "replies"}, body={"results": [1]})
        self.assertEqual(sources.request_json(url, {"with_replies": "true"}, {})["results"], [1])
        self.assertGreater(self.remaining("fxembed_pool:replies"), 80)
        self.assertFalse(self.remaining("fxembed_pool"))
        self.respond()
        sources.request_json(url, {}, {})
        with self.assertRaises(provider_limit.Waiting):
            sources.request_json(url, {"with_replies": "true"}, {})
        self.assertEqual(self.http.call_count, 2)

    def test_unknown_mismatched_or_untrusted_scope_keeps_the_full_deadline(self):
        for scope, host, name in (("evil", sources.pool_client.ORIGIN, "fxembed_pool"),
                                  ("articles", sources.pool_client.ORIGIN, "fxembed_pool"),
                                  ("profile", sources.OFFICIAL, "fxembed")):
            with self.subTest(scope=scope), self.db.transaction(force_rollback=True):
                self.respond(429, headers={"retry-after": "90", "x-fx-pool-scope": scope}, body={"code": 429})
                with self.assertRaises(UpstreamError):
                    self.send(host)
                self.assertGreater(self.remaining(name), 83)
                self.assertEqual(self.remaining(name+":"+scope), 0)

    def test_page_wait_is_bound_to_its_route_and_never_a_provider_pause(self):
        for pool, status, scope, duration, expected in (
            (True, 200, "conversation", "29000", 29),
            (False, 200, "conversation", "29000", 0),
            (True, 200, "media", "29000", 0),
            (True, 503, "conversation", "29000", 0),
            (True, 200, "conversation", "800", 0),
            (True, 200, "conversation", "86400001", 0),
            (True, 200, "conversation", "-1", 0),
            (True, 200, "conversation", "1.0", 0),
        ):
            with self.subTest(pool=pool, scope=scope, status=status, duration=duration):
                read = provider_limit.Request(not pool, pool=pool)
                read.route = "conversation"
                with patch("worker.provider_limit.time.time", return_value=1_800_000_000):
                    read.headers(status, {"x-fx-pool-scope": scope, "X-FX-POOL-NEXT-MS": duration})
                self.assertEqual(read.page_retry_at, 1_800_000_000 + expected if expected else None)
                self.assertEqual(read.delay, 0)
                self.assertIsNone(read.paced_until)
        self.assertEqual(self.remaining("fxembed_pool"), 0)
        self.assertEqual(self.remaining("fxembed_pool:pace:conversation"), 0)

    def test_pinned_ticket_obeys_its_own_longer_wait_without_holding_other_readers(self):
        from datetime import UTC, datetime

        url = sources.pool_client.ORIGIN + "/2/conversation/123"
        for pinned in (True, False):
            with self.subTest(pinned=pinned), self.db.transaction(force_rollback=True):
                self.respond(503, headers={
                    "X-Fx-Pool-Scope": "conversation", "X-Fx-Pool-Pace-Ms": "2500",
                    "X-Fx-Pool-Wait-Ms": "29000",
                })
                params = {"pool_page": "opaque"} if pinned else {}
                with self.assertRaises(provider_limit.Waiting) as caught:
                    sources.request_json(url, params, {})
                wait = caught.exception
                self.assertEqual(wait.shared, not pinned)
                self.assertAlmostEqual(
                    (wait.until - datetime.now(UTC)).total_seconds(), 29 if pinned else 2.5, delta=1
                )
                self.assertAlmostEqual(self.remaining("fxembed_pool:pace:conversation"), 2.5, delta=1)
                self.assertEqual(self.remaining("fxembed_pool"), 0)

    def test_busy_local_slot_releases_an_expired_probe_without_pausing_the_pool(self):
        origin = sources.pool_client.ORIGIN
        for headers in (
            {"X-Fx-Pool-Wait-Ms": "1200"},
            {"X-Fx-Pool-Wait-Ms": "7900", "X-Fx-Pool-Pace-Ms": "7900",
             "X-Fx-Pool-Scope": "conversation"},
        ):
            with self.subTest(headers=headers), self.db.transaction(force_rollback=True):
                self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed_pool',now()-interval '1 second')")
                self.respond(503, headers=headers)
                with self.assertRaises(provider_limit.Waiting):
                    sources.request_json(origin + "/2/conversation/35", {}, {})
                self.assertEqual(self.remaining("fxembed_pool"), 0)
                self.respond()
                self.send(origin)

    def test_pool_pacing_is_local_and_a_probe_cannot_shorten_a_global_pause(self):
        url = sources.pool_client.ORIGIN + "/2/conversation/35"
        self.respond(headers={"X-Fx-Pool-Scope": "conversation", "X-Fx-Pool-Pace-Ms": "7900"})
        sources.request_json(url, {}, {})
        self.assertGreater(self.remaining("fxembed_pool:pace:conversation"), 6)
        self.assertEqual(self.remaining("fxembed_pool"), 0)
        with self.assertRaises(provider_limit.Waiting):
            sources.request_json(url, {}, {})
        self.assertEqual(self.http.call_count, 1)
        self.respond(429, headers={"Retry-After": "900"}, body={"code": 429})
        with self.assertRaises(UpstreamError):
            self.send(sources.pool_client.ORIGIN)
        self.assertGreater(self.remaining("fxembed_pool"), 890)
        with self.assertRaises(provider_limit.Waiting) as blocked:
            sources.request_json(url, {}, {})
        self.assertTrue(blocked.exception.shared)
        self.assertEqual(self.http.call_count, 2)

    @patch("worker.pool_client.enabled", return_value=True)
    def test_pool_retry_after_does_not_mark_the_initial_page_finished(self, _):
        initial = self.first("pool")
        self.respond(429, headers={"Retry-After": "55"}, body={"code": 429})
        with self.assertRaises(UpstreamError) as caught:
            self.send(sources.pool_client.ORIGIN)
        jobs.handle_failure(self.db, initial, caught.exception)
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.db.execute("UPDATE public_target_holds SET retry_at=now()-interval '1 second'")
        self.expire()
        next_page = jobs.claim(self.db, lane="pool")
        self.assertIsNotNone(next_page)
        self.assertEqual((next_page["job_id"], next_page["priority"]), (initial["job_id"], FIRST_CAPTURE))

    @patch("worker.pool_client.enabled", return_value=True)
    def test_shared_wait_preserves_both_issuers_positions(self, _):
        ticket = "p1." + "a" * 66
        queue(self.db, "status", "two", {
            "id": "81", "scope": "two", "source": "fxembed",
            "pool": {"post": "81", "ranking": "likes", "pages": 2, "next": ticket, "paged": True,
                     "holdUntil": 4_000_000_000},
        })
        self.db.execute("""INSERT INTO source_progress(scope,state,cursor,pages,endpoint)
                           VALUES ('two:fxembed','in_progress','anon-position',3,'fxembed-v2-conversation')""")
        pool = jobs.claim(self.db, lane="pool")
        pool["_poolLease"] = True
        jobs.handle_failure(self.db, pool, provider_limit.pacing_wait(100, provider_limit.POOL))
        ordinary = jobs.claim(self.db, lane="source")
        self.assertEqual(ordinary["payload"]["pool"]["next"], ticket)
        self.assertNotIn("holdUntil", ordinary["payload"]["pool"])
        self.expire()
        self.respond(429, body={"code": 429})
        with self.assertRaises(UpstreamError) as caught:
            self.send()
        jobs.handle_failure(self.db, ordinary, caught.exception)
        reclaimed = jobs.claim(self.db, lane="pool")
        self.assertEqual(reclaimed["payload"]["pool"]["next"], ticket)
        saved = self.db.execute("SELECT cursor,pages FROM source_progress WHERE scope='two:fxembed'").fetchone()
        self.assertEqual(saved, {"cursor":"anon-position", "pages":3})

    @patch("worker.pool_client.enabled", return_value=True)
    def test_local_pacing_is_not_a_target_wait(self, _):
        initial = self.first()
        wait = provider_limit.pacing_wait(45, provider_limit.OFFICIAL)
        jobs.handle_failure(self.db, initial, wait)
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        moved = jobs.claim(self.db, lane="pool")
        self.assertIsNotNone(moved)
        self.assertEqual((moved["job_id"], moved["attempts"]), (initial["job_id"], 1))
        self.http.assert_not_called()

    @patch("worker.pool_client.enabled", return_value=True)
    def test_failed_initial_page_keeps_boost_until_saved(self, _):
        initial = self.first()
        jobs.handle_failure(self.db, initial, UpstreamError(500))
        self.assertEqual(jobs.claim(self.db, lane="pool")["priority"], FIRST_CAPTURE)

    def _read_for(self, uid, status=403, body=None, **extra):
        job = {"job_type": "timeline", "payload": {"source": "fxembed", "anchorUserId": str(uid), **extra}}
        with provider_limit.monitor(job):
            self.respond(status, body=body)
            if status == 403:
                with self.assertRaises((UpstreamError, sources.SourceError) if body else UpstreamError) as caught:
                    self.send()
                self.assertFalse(getattr(caught.exception, "limit_recorded", False))
            else:
                self.send()

    @patch("worker.pool_client.enabled", return_value=True)
    def test_cross_account_403_burst_defers_only_that_reader_and_keeps_new_jobs_first(self, _):
        self.enterContext(patch("worker.provider_limit._denials", provider_limit.DenialWindow()))
        for uid in range(1, 5):
            self._read_for(uid)
        self._read_for(5, 200, {"code": 403})
        self.assertAlmostEqual(self.remaining(), 60, delta=2)
        self.assertEqual(self.remaining(provider_limit.POOL), 0)
        with self.assertRaises(provider_limit.Waiting):
            self.send()
        self.assertEqual(self.http.call_count, 5)
        queue(self.db, "status", "new", {"id": "91", "source": "fxembed"}, priority=FIRST_CAPTURE)
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        moved = jobs.claim(self.db, lane="pool")
        self.assertEqual((moved["priority"], moved["attempts"]), (FIRST_CAPTURE, 1))
        self.assertIsNone(self.db.execute("SELECT 1 FROM public_target_holds").fetchone())
        self.expire()
        with patch.object(provider_limit, "_recovered", {}) as recovered:
            self._read_for(6, 200)
            self.assertEqual(list(recovered), [provider_limit.OFFICIAL])
        self.assertEqual(self.remaining(), 0)

    def test_reader_incident_never_shortens_a_concurrent_explicit_limit(self):
        self.enterContext(patch("worker.provider_limit._denials", provider_limit.DenialWindow()))
        for uid in range(1, 5):
            self._read_for(uid)
        job = {"job_type": "timeline", "payload": {"source": "fxembed", "anchorUserId": "5"}}
        with provider_limit.monitor(job), self.assertRaises(UpstreamError) as caught, provider_limit.Request(True) as req:
            provider_limit._pause(600, None, provider_limit.OFFICIAL)
            req.headers(403, {})
            req.generic_forbidden = True
            raise UpstreamError(403)
        self.assertAlmostEqual(self.remaining(), 600, delta=2)
        self.assertFalse(getattr(caught.exception, "limit_recorded", False))
        self.assertEqual(caught.exception.status, 403)

    def test_private_repeated_explicit_and_scattered_denials_never_close_a_reader(self):
        self.enterContext(patch("worker.provider_limit._denials", provider_limit.DenialWindow()))
        for uid in range(1, 8):
            self._read_for(1)
        for uid in range(2, 9):
            self._read_for(uid, body={"reason": "blocked"})
            self._read_for(uid, privateUid=str(uid))
        for uid in range(9, 16):
            self._read_for(uid, 200)
            self._read_for(uid)
        self.assertEqual(self.remaining(), 0)

    def test_denial_window_is_bounded_by_time_reader_and_distinct_owner(self):
        history = provider_limit.DenialWindow()
        for uid in range(1, 5):
            self.assertFalse(history.observe("a", str(uid), True, 1))
            self.assertFalse(history.observe("b", str(uid), True, 1))
        self.assertFalse(history.observe("a", "5", True, 32))
        self.assertFalse(history.observe("b", "1", True, 20))
        self.assertTrue(history.observe("b", "5", True, 20))
        self.assertFalse(history.observe("b", "6", True, 21))

    def test_429_without_hint_stops_all_lanes_and_backs_off_only_once_per_probe(self):
        self.respond(429)
        for delay in (60, 120, 300, 300):
            with self.assertRaises(UpstreamError) as caught:
                self.send()
            self.assertEqual(caught.exception.status, 429)
            self.assertAlmostEqual(self.remaining(), delay, delta=2)
            with self.assertRaises(provider_limit.Waiting):
                self.send()
            self.expire()
        self.assertEqual(self.http.call_count, 4)
        self.assertEqual(self.gate.finish.call_args_list, [call(t) for t in (60, 120, 300, 300)])
        self.respond()
        self.send()
        self.assertEqual(self.remaining(), 0)
        self.gate.finish.assert_called_with(0)
        self.assertIsNone(
            self.db.execute(
                "SELECT 1 FROM provider_limit_state WHERE provider='fxembed'"
            ).fetchone()
        )
        self.respond(429)
        with self.assertRaises(UpstreamError):
            self.send()
        self.assertAlmostEqual(self.remaining(), 60, delta=2)

    def test_strongest_explicit_deadline_survives_headers_and_error_body(self):
        for status, headers, data, expected in (
            (429, {"Retry-After": "9"}, {"retry_after": 84}, 84),
            (429, {"Retry-After": "200"}, {"retryAfter": 12}, 200),
            (429, {}, {"retryAfter": 17}, 17),
            (503, {"Retry-After": "18"}, {"error": {"code": 88, "retry_after": 350}}, 350),
            (
                200,
                {"RateLimit-Remaining": "0", "RateLimit-Reset": "7"},
                {"code": 429, "retryAfter": 90000},
                90000,
            ),
            (200, {"RateLimit-Reset": "70"}, {"code": 429, "retryAfter": 32}, 70),
            (200, {}, {"code": 429, "retryAfter": 33, "retry_after": 12}, 33),
            (200, {}, {"code": 429, "retry_after": 22.9}, 23),
        ):
            with self.subTest(status=status, data=data):
                self.db.execute("DELETE FROM provider_cooldowns")
                self.http.reset_mock()
                self.respond(status, headers, data)
                with self.assertRaises(UpstreamError) as caught:
                    sources.fetch_page("fxembed", "status", "33", None)
                self.assertEqual(caught.exception.retry_after, expected)
                self.assertAlmostEqual(self.remaining(), expected, delta=2)
                self.gate.finish.assert_called_with(expected)
                self.assertEqual(self.http.call_count, 1)

    def test_unhinted_429_blocks_other_lanes_while_reading_its_error_payload(self):
        self.respond(429)

        def read(*args):
            self.assertGreater(self.remaining(), 0)
            with self.assertRaises(provider_limit.Waiting):
                self.send()
            return b'{"retry_after":17}'

        self.response.read.side_effect = read
        with self.assertRaises(UpstreamError) as caught:
            self.send()
        self.assertEqual(caught.exception.retry_after, 17)
        self.assertAlmostEqual(self.remaining(), 17, delta=2)
        self.assertEqual(self.http.call_count, 1)

    def test_late_shorter_body_hint_never_shrinks_another_lanes_limit(self):
        self.respond(429)

        def read(*args):
            self.db.execute(
                """INSERT INTO provider_cooldowns VALUES ('fxembed',clock_timestamp()+interval '2 hours')
                   ON CONFLICT(provider) DO UPDATE SET retry_at=excluded.retry_at"""
            )
            return b'{"retryAfter":40}'

        self.response.read.side_effect = read
        with self.assertRaises(UpstreamError) as err:
            self.send()
        self.assertAlmostEqual(err.exception.retry_after, 7200, delta=2)
        self.assertAlmostEqual(self.remaining(), 7200, delta=2)

    def test_mirror_work_cannot_take_expired_probe_or_clear_official_cooldown(self):
        self.enterContext(
            patch.dict("os.environ", {"FXEMBED_SECONDARY_ORIGIN": "https://mirror.example.org"})
        )
        self.db.execute(
            "INSERT INTO provider_cooldowns VALUES('fxembed',now()-interval '20 seconds')"
        )
        self.send("https://mirror.example.org")
        self.http.assert_called_once()
        self.gate.enter.assert_not_called()
        self.assertLess(self.remaining(), 0)
        for code in (500, 408):
            self.respond(code)
            with self.assertRaises(UpstreamError):
                self.send()
            self.gate.finish.assert_called_with(-1)
            self.assertGreater(self.remaining(), 0)
            self.expire()
        self.respond()
        self.send()
        self.assertEqual(self.remaining(), 0)
        self.gate.finish.assert_called_with(0)

    def test_positive_remote_wait_returns_lease_preserving_cursor_identity_error_and_attempts(self):
        self.db.execute(
            "INSERT INTO targets(handle,source,state,user_id) VALUES('folio','fxembed','syncing','9')"
        )
        payload = {
            "scope": "one",
            "source": "fxembed",
            "anchorUserId": "9",
            "handle": "folio",
            "profileRoute": "media",
        }
        queue(self.db, "timeline", "one", payload)
        self.db.execute("UPDATE jobs SET attempts=3,last_error_code='http_500'")
        self.db.execute(
            """INSERT INTO source_progress(scope,state,pages,cursor)
               VALUES ('one:fxembed','in_progress',3,'opaque')"""
        )
        job = jobs.claim(self.db, lane="source")
        self.gate.enter.return_value = 120
        with self.assertRaises(provider_limit.Waiting) as caught:
            jobs.process(self.db, job)
        jobs.handle_failure(self.db, job, caught.exception)
        self.http.assert_not_called()
        self.gate.finish.assert_not_called()
        self.assertAlmostEqual(self.remaining(), 120, delta=2)
        current = self.db.execute("SELECT * FROM jobs WHERE dedupe_key='one'").fetchone()
        self.assertEqual(current["payload"], payload)
        self.assertEqual(
            (current["attempts"], current["state"], current["last_error_code"]),
            (3, "ready", "http_500"),
        )
        self.assertEqual(
            self.db.execute(
                "SELECT cursor FROM source_progress WHERE scope='one:fxembed'"
            ).fetchone()["cursor"],
            "opaque",
        )
        self.db.execute("UPDATE jobs SET run_after=now()")
        self.assertIsNone(jobs.claim(self.db, lane="source"))

    def test_success_with_zero_quota_saves_cursor_and_only_blocks_official(self):
        self.enterContext(
            patch.dict("os.environ", {"FXEMBED_SECONDARY_ORIGIN": "https://mirror.example.org"})
        )
        self.db.execute(
            "INSERT INTO targets(handle,source,state,user_id) VALUES('folio','fxembed','syncing','9')"
        )
        queue(
            self.db,
            "timeline",
            "page",
            {"scope": "page", "source": "fxembed", "handle": "folio", "anchorUserId": "9"},
        )
        post = {"id": "33", "author": {"id": "9", "screen_name": "folio"}, "text": "saved"}
        self.respond(
            200,
            {"X-Rate-Limit-Remaining": "0", "X-Rate-Limit-Reset": "1800001000", "Retry-After": "5"},
            {"results": [post], "cursor": {"bottom": "next"}},
        )
        with patch("worker.sources.time.time", return_value=1_800_000_000):
            jobs.process(self.db, jobs.claim(self.db, lane="source"))
        self.assertAlmostEqual(self.remaining(), 1000, delta=2)
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM posts WHERE post_id='33'").fetchone())
        self.assertEqual(
            self.db.execute(
                "SELECT cursor FROM source_progress WHERE scope='page:fxembed'"
            ).fetchone()["cursor"],
            "next",
        )
        self.gate.finish.assert_called_once_with(1000)
        with self.assertRaises(provider_limit.Waiting) as waiting:
            self.send()
        self.assertEqual(waiting.exception.provider, "fxembed")
        self.respond()
        self.send("https://mirror.example.org")
        self.assertEqual(self.http.call_count, 2)
        self.assertAlmostEqual(self.remaining(), 1000, delta=2)

    def test_anonymous_sources_have_independent_probes_and_backoff(self):
        mirror = "https://mirror.example.org"
        self.enterContext(patch.dict("os.environ", {"FXEMBED_SECONDARY_ORIGIN": mirror}))
        self.respond(429)
        with self.assertRaises(UpstreamError) as limited:
            self.send(mirror)
        self.assertEqual(limited.exception.provider, "fxembed_mirror")
        self.assertTrue(limited.exception.limit_recorded)
        self.assertAlmostEqual(self.remaining("fxembed_mirror"), 60, delta=2)
        self.assertEqual(self.remaining(), 0)
        with self.assertRaises(provider_limit.Waiting) as wait:
            self.send(mirror)
        self.assertEqual(wait.exception.provider, "fxembed_mirror")
        self.gate.enter.assert_not_called()
        self.gate.finish.assert_not_called()
        with self.assertRaises(UpstreamError) as limited:
            sources.request_json(sources.OFFICIAL + "/2/profile/other", {}, {})
        self.assertEqual(limited.exception.provider, "fxembed")
        self.assertAlmostEqual(self.remaining(), 60, delta=2)
        self.expire()
        with self.assertRaises(UpstreamError):
            self.send(mirror)
        self.assertAlmostEqual(self.remaining("fxembed_mirror"), 120, delta=2)
        self.respond()
        self.send()
        self.assertEqual(self.remaining(), 0)
        self.expire()
        self.send(mirror)
        self.assertEqual(self.remaining("fxembed_mirror"), 0)
        self.assertFalse(self.db.execute("SELECT FROM provider_limit_state").fetchall())
        self.assertEqual(self.gate.finish.call_args_list, [call(60), call(0)])

    def test_cooling_mirror_does_not_hide_primary_content_or_errors(self):
        mirror = "https://mirror.example.org"
        self.enterContext(patch.dict("os.environ", {"FXEMBED_SECONDARY_ORIGIN": mirror}))
        self.db.execute(
            "INSERT INTO provider_cooldowns VALUES('fxembed_mirror',now()+interval '1 hour')"
        )
        post = {"id": "10", "author": {"id": "9"}, "text": "saved", "replies": 2}
        self.respond(body={"status": post, "cursor": {"bottom": "official-next"}})
        conversation = sources.Conversation()
        items, cursor = sources.fetch_page("fxembed", "status", "10", None, conversation=conversation)
        self.assertEqual(([item["id"] for item in items], cursor), (["10"], "official-next"))
        self.assertFalse(conversation.mirror)
        self.assertEqual(self.http.call_count, 1)
        self.respond(body={"status": post})
        items, cursor = sources.fetch_page("fxembed", "status", "10", None)
        self.assertEqual(([item["id"] for item in items], cursor), (["10"], None))
        self.assertEqual(self.http.call_count, 2)
        self.respond(500)
        with self.assertRaises(UpstreamError) as failure:
            sources.fetch_page("fxembed", "status", "10", None)
        self.assertEqual((failure.exception.provider, failure.exception.status), ("fxembed", 500))
        with self.assertRaises(UpstreamError) as failure:
            sources.public_profile("folio")
        self.assertEqual((failure.exception.provider, failure.exception.status), ("fxembed", 500))
        self.assertTrue(all(c.args[1].startswith(sources.OFFICIAL) for c in self.http.call_args_list))
        calls = self.http.call_count
        with self.assertRaises(provider_limit.Waiting) as wait:
            sources.fetch_page(
                "fxembed", "status", "10", "guest-next", conversation=sources.Conversation(mirror=True)
            )
        self.assertEqual(wait.exception.provider, "fxembed_mirror")
        self.assertEqual(self.http.call_count, calls)

    def test_mirror_first_miss_cannot_invent_a_deletion_while_official_waits(self):
        mirror = "https://mirror.example.org"
        self.enterContext(patch.dict("os.environ", {"FXEMBED_SECONDARY_ORIGIN": mirror}))
        self.db.execute("INSERT INTO provider_cooldowns VALUES('fxembed',now()+interval '1 hour')")
        self.respond(404)
        with self.assertRaises(provider_limit.Waiting) as wait:
            sources.fetch_page("fxembed", "status", "10", None,
                               conversation=sources.Conversation(prefer_mirror=True))
        self.assertEqual(wait.exception.provider, "fxembed")
        self.assertIsNone(wait.exception.previous)
        self.http.assert_called_once()
        self.assertTrue(self.http.call_args.args[1].startswith(mirror))
        self.gate.enter.assert_not_called()

    def test_exhausted_header_survives_validation_without_retrying_the_other_host(self):
        mirror = "https://mirror.example.org"
        self.enterContext(patch.dict("os.environ", {"FXEMBED_SECONDARY_ORIGIN": mirror}))
        for raw in (b"not valid JSON", b'{"status": null}'):
            with self.subTest(raw=raw):
                self.db.execute("DELETE FROM provider_cooldowns")
                self.http.reset_mock()
                self.respond(headers={"RateLimit-Remaining": "0", "RateLimit-Reset": "80"})
                self.response.read.return_value = raw
                with self.assertRaises(sources.SourceError) as error:
                    sources.fetch_page(
                        "fxembed", "status", "10", None,
                        conversation=sources.Conversation(prefer_mirror=True),
                    )
                self.assertEqual(error.exception.provider, "fxembed_mirror")
                self.assertTrue(error.exception.limit_recorded)
                self.assertAlmostEqual(error.exception.retry_after, 80, delta=2)
                self.assertEqual(self.remaining(), 0)
                self.http.assert_called_once()
        self.gate.enter.assert_not_called()

    def test_exhausted_primary_saves_post_without_querying_mirror_for_replies(self):
        mirror = "https://mirror.example.org"
        self.enterContext(patch.dict("os.environ", {"FXEMBED_SECONDARY_ORIGIN": mirror}))
        post = {"id": "10", "author": {"id": "9"}, "text": "saved", "replies": 2}
        self.respond(headers={"Retry-After": "75"}, body={"status": post})
        items, cursor = sources.fetch_page("fxembed", "status", "10", None)
        self.assertEqual(([item["id"] for item in items], cursor), (["10"], None))
        self.http.assert_called_once()
        self.assertAlmostEqual(self.remaining(), 75, delta=2)
        self.assertEqual(self.remaining("fxembed_mirror"), 0)

    def test_http_denial_cannot_be_overridden_by_ambiguous_suspension(self):
        mirror = "https://mirror.example.org"
        self.enterContext(patch.dict("os.environ", {"FXEMBED_SECONDARY_ORIGIN": mirror}))
        for status in (401, 403):
            self.http.reset_mock()
            self.respond(status, body={"reason": "suspended", "id": "9"})
            with self.assertRaises(UpstreamError) as error:
                sources.public_profile("folio")
            self.assertEqual(error.exception.status, status)
            self.assertEqual(error.exception.provider, "fxembed")
            self.http.assert_called_once()

    def test_queued_request_rechecks_shared_state_after_pacing(self):
        self.pace.side_effect = lambda *args: self.db.execute(
            "INSERT INTO provider_cooldowns VALUES('fxembed',now()+interval '40 minutes')"
        )
        with self.assertRaises(provider_limit.Waiting):
            self.send()
        self.gate.enter.assert_not_called()
        self.http.assert_not_called()

    def test_another_worker_paused_while_waiting_for_remote_permission(self):
        def pause_elsewhere():
            self.db.execute(
                "INSERT INTO provider_cooldowns VALUES('fxembed',now()+interval '40 minutes')"
            )
            return 0

        self.gate.enter.side_effect = pause_elsewhere
        with self.assertRaises(provider_limit.Waiting):
            self.send()
        self.http.assert_not_called()
        self.gate.finish.assert_called_once_with(-1)
        self.assertAlmostEqual(self.remaining(), 2400, delta=2)

    def test_blocked_alternate_after_real_failure_keeps_exactly_one_attempt(self):
        queue(self.db, "status", "post", {"scope": "post", "id": "77", "source": "fxembed"})
        self.respond(500)
        self.gate.enter.side_effect = [0, 600]
        job = jobs.claim(self.db, lane="source")
        with self.assertRaises(provider_limit.Waiting) as caught:
            jobs.process(self.db, job)
        jobs.handle_failure(self.db, job, caught.exception)
        self.assertEqual(self.http.call_count, 1)
        self.gate.finish.assert_called_once_with(-1)
        row = self.db.execute("SELECT * FROM jobs WHERE dedupe_key='post'").fetchone()
        self.assertEqual(
            (row["attempts"], row["last_error_code"], row["state"]), (1, "http_500", "ready")
        )
        self.assertEqual(row["payload"]["source"], "fxembed")
        self.assertAlmostEqual(self.remaining(), 600, delta=2)

    def test_successful_profile_followed_by_a_blocked_page_keeps_identity_and_budget(self):
        self.db.execute(
            "INSERT INTO targets(handle,source,state) VALUES('folio','fxembed','syncing')"
        )
        queue(
            self.db, "timeline", "head", {"scope": "head", "source": "fxembed", "handle": "folio"}
        )
        self.respond(
            200,
            {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1800000300"},
            {"profile": {"id": "9", "screen_name": "folio"}},
        )
        job = jobs.claim(self.db, lane="source")
        with (
            patch("worker.sources.time.time", return_value=1_800_000_000),
            patch.object(self.db, "commit"),
            self.assertRaises(provider_limit.Waiting) as caught,
        ):
            jobs.process(self.db, job, early_profile=True)
        jobs.handle_failure(self.db, job, caught.exception)
        self.assertEqual(self.http.call_count, 1)
        self.gate.finish.assert_called_once_with(300)
        row = self.db.execute("SELECT * FROM jobs WHERE dedupe_key='head'").fetchone()
        self.assertEqual(row["payload"]["anchorUserId"], "9")
        self.assertEqual((row["attempts"], row["state"]), (0, "ready"))
        self.assertEqual(
            self.db.execute("SELECT user_id FROM targets WHERE handle='folio'").fetchone()[
                "user_id"
            ],
            "9",
        )

    def test_unavailable_probe_is_single_and_leaves_a_retry_deadline(self):
        self.db.execute(
            "INSERT INTO provider_cooldowns VALUES('fxembed',now()-interval '10 seconds')"
        )

        def while_in_flight(*args, **kwargs):
            with self.assertRaises(provider_limit.Waiting):
                self.send()
            raise TimeoutError()

        self.http.side_effect = while_in_flight
        with self.assertRaises(TimeoutError):
            self.send()
        self.assertEqual(self.http.call_count, 1)
        self.assertGreater(self.remaining(), 0)
        self.gate.finish.assert_called_once_with(-1)

    def test_old_success_must_not_erase_a_newer_limit(self):
        self.db.execute(
            "INSERT INTO provider_cooldowns VALUES('fxembed',now()-interval '10 seconds')"
        )

        def during_probe(*args, **kwargs):
            self.db.execute(
                "UPDATE provider_cooldowns SET retry_at=clock_timestamp()+interval '2 hours'"
            )
            return b'{"results":[]}'

        self.response.read.side_effect = during_probe
        self.send()
        self.assertAlmostEqual(self.remaining(), 7200, delta=2)

    def test_json_limit_or_transport_retry_after_stops_fallback_even_on_single_origin(self):
        for status, headers, body, expected in (
            (200, {}, {"code": "429"}, 60),
            (200, {}, {"status": 429, "retry_after": 75}, 75),
            (503, {}, {"error": {"code": "RATE_LIMITED"}}, 60),
            (200, {}, {"errors": [{"code": 88, "message": "Rate limit exceeded"}]}, 60),
            (500, {}, {"message": "Too many requests"}, 60),
            (503, {"retry-after": "120"}, {}, 120),
            (429, {"retry-after": "Thu, 01 Jan 1970 00:02:10 GMT"}, {}, 130),
        ):
            with (
                self.subTest(status=status, body=body),
                patch("worker.sources.time.time", return_value=0),
            ):
                self.db.execute("DELETE FROM provider_cooldowns")
                self.http.reset_mock()
                self.respond(status, headers, body)
                with self.assertRaises(UpstreamError):
                    sources.fetch_page("fxembed", "status", "33", None)
                self.assertAlmostEqual(self.remaining(), expected, delta=2)
                self.assertEqual(self.http.call_count, 1)

    def test_plain_500_or_user_text_is_not_a_throttle_and_non_official_traffic_is_not_reported(
        self,
    ):
        self.respond(500, {}, {"error": "unknown failure"})
        with self.assertRaises(UpstreamError):
            self.send()
        self.respond(200, {}, {"status": {"id": "33", "text": "Too many requests"}})
        self.send()
        self.assertEqual(self.remaining(), 0)
        self.assertEqual(self.gate.finish.call_args_list, [call(-1), call(0)])
        self.enterContext(
            patch.dict("os.environ", {"FXEMBED_SECONDARY_ORIGIN": "https://mirror.example.org"})
        )
        self.respond(429, {"Retry-After": "65"})
        with self.assertRaises(UpstreamError):
            self.send("https://mirror.example.org")
        self.assertEqual(self.gate.enter.call_count, 2)
        self.assertEqual(self.gate.finish.call_count, 2)
        self.assertEqual(self.remaining(), 0)
        self.assertAlmostEqual(self.remaining("fxembed_mirror"), 65, delta=2)
        self.respond()
        sources.request_json("https://api.twitterapi.io/twitter/user/info", {"userName": "folio"}, {})
        self.assertEqual(self.gate.enter.call_count, 2)


class RecoveryRace(TestCase):
    def test_simultaneous_connections_get_one_probe_after_restart(self):
        with connect() as db:
            self.assertTrue(db.info.dbname.startswith(("xarchive_test_", "xarchive_checks_")))
            db.execute(
                "INSERT INTO provider_cooldowns VALUES ('fxembed',clock_timestamp()-interval '5 minutes')"
            )

        def cleanup():
            with connect() as db:
                db.execute("DELETE FROM provider_cooldowns WHERE provider='fxembed'")

        self.addCleanup(cleanup)
        start = Barrier(2)
        blocked = Event()

        def read():
            with provider_limit.monitor():
                start.wait(5)
                try:
                    # Simulate processes that do not share the local host
                    # mutex. The database lease must protect the probe even
                    # when both workers reach admission at the same time.
                    sources._dispatch(sources.OFFICIAL + "/2/profile/folio", {}, {})
                    return "probe"
                except provider_limit.Waiting:
                    blocked.set()
                    return "blocked"

        def response(*args):
            self.assertTrue(blocked.wait(5))
            return b'{"code":200}'

        with (
            patch("worker.sources.pace"),
            patch("worker.provider_limit.official_gate") as gate,
            patch("worker.sources.urllib3.PoolManager") as factory,
            ThreadPoolExecutor(2) as pool,
        ):
            gate.enter.return_value = 0
            http = factory.return_value.__enter__.return_value.request
            result = http.return_value.__enter__.return_value
            result.status, result.headers = 200, {}
            result.read.side_effect = response
            futures = [pool.submit(read), pool.submit(read)]
            self.assertCountEqual([f.result(timeout=10) for f in futures], ["probe", "blocked"])
            gate.enter.assert_called_once_with()
            gate.finish.assert_called_once_with(0)
            self.assertEqual(http.call_count, 1)
        with connect() as db:
            self.assertIsNone(
                db.execute("SELECT 1 FROM provider_cooldowns WHERE provider='fxembed'").fetchone()
            )
