"""Pool admission across primary lanes and optional fallbacks. No external HTTP."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic
from unittest import TestCase
from unittest.mock import patch

from worker import pool_client, provider_limit, sources
from worker.database import connect
from worker.media import UpstreamError


def send(number):
    with provider_limit.monitor(), sources.pool_primary():
        return sources.request_json(pool_client.ORIGIN + f"/2/status/{number}", {}, {})


class PoolDispatch(TestCase):
    def setUp(self):
        self.enterContext(patch.object(sources, "_next_request", {}))
        self.enterContext(patch.object(sources, "_pause_until", {}))
        with connect() as db:
            self.assertTrue(db.info.dbname.startswith(("xarchive_test_", "xarchive_checks_")))
        self.addCleanup(self.clear)

    def clear(self):
        with connect() as db:
            db.execute("DELETE FROM provider_cooldowns WHERE provider='fxembed_pool'")

    def test_other_slot_can_lower_the_budget_while_a_lane_is_pacing(self):
        endpoint = pool_client.ORIGIN + "/2/status/3"

        def response_arrives(delay):
            sources._observe_budget(endpoint, {"RateLimit-Remaining": "1", "RateLimit-Reset": "90"})

        with (
            sources.public_client(),
            patch("worker.sources.time.sleep", side_effect=response_arrives),
            patch("worker.sources.time.monotonic", return_value=10),
            patch.object(sources, "_request_json") as network,
        ):
            sources.pace(endpoint)
            with self.assertRaises(provider_limit.Waiting) as exc:
                send(3)
            self.assertEqual(exc.exception.provider, provider_limit.POOL)
            network.assert_not_called()

    def test_nested_fallback_cannot_take_a_second_pool_slot_or_wait_on_itself(self):
        error = UpstreamError(502)
        error.provider = provider_limit.OFFICIAL
        path = "/2/status/2"

        def receive(url, *args):
            if url.endswith("/1"):
                return {"supplement": sources._pool_page(error, path, {})}
            return {"code": 200}

        with (
            patch.object(sources, "pace"),
            patch.object(sources, "_request_json", side_effect=receive),
            patch.object(pool_client, "prepare", return_value=(pool_client.ORIGIN + path, {}, {})),
        ):
            first = sources.request_json(pool_client.ORIGIN + "/2/status/1", {}, {})
            self.assertIsNone(first["supplement"])
            self.assertEqual(sources._pool_page(error, path, {}), {"code": 200})

    def test_worker_queue_full_is_not_an_upstream_outage(self):
        with patch("worker.sources.urllib3.PoolManager") as manager:
            response = manager.return_value.__enter__.return_value.request.return_value.__enter__.return_value
            response.status = 503
            response.headers = {"X-Fx-Pool-Wait-Ms": "1600"}
            with self.assertRaises(provider_limit.Waiting) as caught:
                send(7)
            self.assertEqual(caught.exception.provider, provider_limit.POOL)
            with connect() as db:
                self.assertFalse(db.execute(
                    "SELECT 1 FROM provider_cooldowns WHERE provider='fxembed_pool'"
                ).fetchone())
            response.headers["Retry-After"] = "120"
            response.read.return_value = b"{}"
            with self.assertRaises(UpstreamError) as caught:
                send(8)
            self.assertGreaterEqual(caught.exception.retry_after, 119)

    def test_primary_and_supplement_share_two_slots_and_one_start_interval(self):
        entered = [Event() for _ in range(3)]
        started = {}
        release = Event()

        def receive(url, *args):
            n = int(url.rsplit("/", 1)[1])
            started[n] = monotonic()
            entered[n].set()
            self.assertTrue(release.wait(5))
            return {"code": 200}

        error = UpstreamError(502)
        error.provider = provider_limit.OFFICIAL
        path = "/2/status/2"
        with (
            patch.object(sources, "_request_json", side_effect=receive),
            patch.object(pool_client, "prepare", return_value=(pool_client.ORIGIN + path, {}, {})),
            ThreadPoolExecutor(3) as threads,
        ):
            try:
                first = threads.submit(send, 0)
                self.assertTrue(entered[0].wait(2))
                second = threads.submit(send, 1)
                self.assertTrue(entered[1].wait(2))
                self.assertGreaterEqual(started[1] - started[0], 0.22)
                third = threads.submit(sources._pool_page, error, path, {})
                self.assertFalse(entered[2].wait(0.55))
            finally:
                release.set()
            for future in (first, second, third):
                self.assertEqual(future.result(3), {"code": 200})

    def test_late_success_does_not_clear_429_or_allow_queued_request(self):
        started = Event()
        finish = Event()

        def receive(url, params, headers, attempt):
            if url.endswith("/1"):
                started.set()
                self.assertTrue(finish.wait(5))
                return {"code": 200}
            attempt.headers(429, {"Retry-After": "120"})
            raise UpstreamError(429, 120)

        with (
            patch.object(sources, "pace"),
            patch.object(sources, "_request_json", side_effect=receive) as network,
            ThreadPoolExecutor(2) as threads,
        ):
            try:
                first = threads.submit(send, 1)
                self.assertTrue(started.wait(2))
                with self.assertRaises(UpstreamError):
                    threads.submit(send, 2).result(2)
                with self.assertRaises(provider_limit.Waiting):
                    threads.submit(send, 3).result(2)
            finally:
                finish.set()
            self.assertEqual(first.result(2), {"code": 200})
            with self.assertRaises(provider_limit.Waiting):
                send(4)
            self.assertEqual(network.call_count, 2)

    def test_expired_cooldown_still_admits_only_one_probe(self):
        with connect() as db:
            db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed_pool',now()-interval '1 second')")
        started = Event()
        finish = Event()

        def receive(*args):
            started.set()
            self.assertTrue(finish.wait(5))
            return {"code": 200}

        with (
            patch.object(sources, "pace"),
            patch.object(sources, "_request_json", side_effect=receive) as network,
            ThreadPoolExecutor(2) as threads,
        ):
            try:
                first = threads.submit(send, 1)
                self.assertTrue(started.wait(2))
                with self.assertRaises(provider_limit.Waiting):
                    threads.submit(send, 2).result(2)
            finally:
                finish.set()
            first.result(2)
            self.assertEqual(network.call_count, 1)
            self.assertEqual(send(3), {"code": 200})
