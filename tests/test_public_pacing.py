"""Synthetic clocks and offline HTTP responses exercise the real public reader."""

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest import TestCase
from unittest.mock import patch

from worker import jobs, pool_client, sources


class PublicPacing(TestCase):
    def setUp(self):
        self.now = 100.0
        self.primary = sources.OFFICIAL + "/2/status/11"
        self.mirror = "https://mirror.example.net/2/status/11"
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "ARCHIVE_PAGE_INTERVAL": "1",
                    "ARCHIVE_FXEMBED_RPM": "120",
                    "ARCHIVE_MIRROR_INTERVAL": "6",
                    "ARCHIVE_SOURCE_WORKERS": "2",
                    "ARCHIVE_MEDIA_WORKERS": "2",
                    "FXEMBED_SECONDARY_ORIGIN": "https://mirror.example.net",
                },
            )
        )
        self.enterContext(patch.object(sources, "_next_request", {}))
        self.enterContext(patch.object(sources, "_pause_until", 0))
        self.enterContext(patch("worker.sources.time.monotonic", side_effect=lambda: self.now))
        self.enterContext(patch("worker.sources.time.sleep", side_effect=self.wait))
        self.enterContext(patch("worker.provider_limit.official_gate")).enter.return_value = 0

    def wait(self, delay):
        self.now += delay

    def test_a_moving_budget_cannot_chain_indefinite_waits_on_the_host_lock(self):
        from worker import provider_limit, source_manager, source_registry

        host = "api.fxtwitter.com"
        sources._next_request[host] = self.now + 8
        advanced = []

        def reschedule(delay):
            self.wait(delay)
            advanced.append(delay)
            if len(advanced) == 1:
                sources._next_request[host] = self.now + 8

        official = source_registry.source("official")
        before = source_manager.snapshot(official, "status")
        with (patch("worker.sources.time.sleep", side_effect=reschedule),
              patch.object(sources, "_request_json") as transport,
              sources.public_client(), self.assertRaises(provider_limit.Waiting) as caught):
            sources.request_json(self.primary, {}, {})
        self.assertTrue(caught.exception.shared)
        self.assertEqual(caught.exception.provider, provider_limit.OFFICIAL)
        self.assertEqual(advanced, [8])
        self.assertEqual(sources._next_request[host], 116.0)
        self.assertFalse(sources._host_locks[host].locked())
        transport.assert_not_called()
        after = source_manager.snapshot(official, "status")
        self.assertEqual(after["active"], 0)
        self.assertEqual(after["failures"], before["failures"])
        self.assertEqual(after["limit"], before["limit"])

    def test_admission_waits_have_one_deadline_and_never_charge_an_unsent_attempt(self):
        from worker import provider_limit, source_manager

        host = "api.fxtwitter.com"
        occupied = threading.Lock()
        occupied.acquire()
        with (patch.object(sources, "_host_locks", {host: occupied}),
              patch.object(source_manager, "ADMISSION_TIMEOUT", 0.025),
              patch.object(sources, "_request_json", return_value={"code": 200}) as transport,
              ThreadPoolExecutor(1) as pool):
            def blocked():
                with sources.public_client():
                    sources.request_json(self.primary, {}, {})
            future = pool.submit(blocked)
            try:
                with self.assertRaises(provider_limit.Waiting):
                    future.result(timeout=1)
                transport.assert_not_called()
                self.assertNotIn(host, sources._next_request)
                self.assertTrue(occupied.locked())
            finally:
                occupied.release()
            sources.request_json(self.primary, {}, {})
            transport.assert_called_once()

    def test_separate_pacing_and_official_documented_ceiling(self):
        sources.pace(self.primary)
        sources.pace(self.mirror)
        sources.pace(self.primary)
        self.assertEqual(self.now, 100.5)
        sources.pace(self.mirror)
        self.assertEqual(self.now, 106.0)
        with patch.dict(os.environ, {"ARCHIVE_FXEMBED_RPM": "20000"}):
            sources.pace(self.primary)
            for _ in range(1000):
                sources.pace(self.primary)
            self.assertEqual(round(self.now - 106, 4), 60)

    def test_rate_applies_to_the_whole_pool(self):
        endpoint = pool_client.ORIGIN + "/2/status/1"
        with patch.dict(os.environ, ARCHIVE_POOL_RPM="3750"):
            sources.pace(endpoint)
            for _ in range(3750):
                sources.pace(endpoint)
            self.assertEqual(round(self.now - 100, 4), 60)
        with patch.dict(os.environ, ARCHIVE_POOL_RPM="100"):
            sources.pace(endpoint)
            sources.pace(endpoint)
            self.assertAlmostEqual(self.now, 160.616)

    def test_recovery_ramps_only_a_reopened_source_and_keeps_lower_operator_limits(self):
        limits = sources.provider_limit
        with patch.object(limits, "_recovered", {limits.OFFICIAL: self.now}), patch.dict(
            os.environ, ARCHIVE_FXEMBED_RPM="1000", ARCHIVE_POOL_RPM="1500",
        ):
            for elapsed, expected in ((0, 0.25), (15, 0.125), (30, 1/12), (60, 0.06)):
                self.now = 100 + elapsed
                sources.pace(self.primary)
                sources.pace(self.primary)
                self.assertAlmostEqual(self.now, 100 + elapsed + expected)
            self.now = 102
            sources.pace(pool_client.ORIGIN + "/2/status/11")
            sources.pace(pool_client.ORIGIN + "/2/status/11")
            self.assertAlmostEqual(self.now, 102.04)
            sources._next_request.clear()
            os.environ["ARCHIVE_FXEMBED_RPM"] = "60"
            sources.pace(self.primary)
            sources.pace(self.primary)
            self.assertAlmostEqual(self.now, 103.04)

    def test_low_remaining_budget_slows_the_next_call_without_blocking_the_mirror(self):
        with patch("worker.sources.urllib3.PoolManager") as manager:
            response = manager.return_value.__enter__.return_value.request.return_value.__enter__.return_value
            response.status = 200
            response.headers = {"RateLimit-Remaining": "4", "RateLimit-Reset": "12"}
            response.read.return_value = b'{"code":200}'
            sources.request_json(self.primary, {}, {})
            sources.pace(self.mirror)
            self.assertEqual(self.now, 100.0)
            sources.pace(self.primary)
            self.assertEqual(self.now, 103.0)

    def test_official_and_pool_have_independent_bounded_overlap(self):
        with patch.dict(os.environ, ARCHIVE_SOURCE_WORKERS="24", ARCHIVE_POOL_WORKERS="6"):
            for origin, limit in ((sources.OFFICIAL, 24), (pool_client.ORIGIN, 6)):
                with self.subTest(origin=origin):
                    self.check_limit(origin, limit)

    def test_thirty_pool_readers_share_the_same_admission_gate(self):
        with patch.dict(os.environ, ARCHIVE_POOL_WORKERS="30"):
            self.check_limit(pool_client.ORIGIN, 30)

    def check_limit(self, origin, limit):
        entered = [threading.Event() for _ in range(limit + 1)]
        release = threading.Event()

        def transport(url, *args):
            entered[int(url.rsplit("/", 1)[1])].set()
            self.assertTrue(release.wait(5))
            return {"code": 200}

        with (
            patch.object(sources, "_request_json", side_effect=transport),
            ThreadPoolExecutor(limit + 1) as threads,
        ):
            try:
                tasks = [threads.submit(sources.request_json, f"{origin}/2/status/{i}", {}, {})
                         for i in range(limit)]
                self.assertTrue(all(event.wait(1) for event in entered[:-1]))
                extra = threads.submit(sources.request_json, f"{origin}/2/status/{limit}", {}, {})
                self.assertFalse(entered[-1].wait(0.12))
            finally:
                release.set()
            for future in [*tasks, extra]:
                self.assertEqual(future.result(2), {"code": 200})

    def test_single_lane_still_serializes_until_response(self):
        entered = threading.Event()
        release = threading.Event()
        overlap = threading.Event()

        def transport(url, *args):
            if url.endswith("11"):
                entered.set()
                release.wait(2)
            elif not release.is_set():
                overlap.set()
            return {"code": 200}

        with (
            patch.dict(os.environ, ARCHIVE_SOURCE_WORKERS="1"),
            patch.object(sources, "_request_json", side_effect=transport),
            ThreadPoolExecutor(2) as pool,
        ):
            first = pool.submit(sources.request_json, self.primary, {}, {})
            self.assertTrue(entered.wait(1))
            second = pool.submit(sources.request_json, self.primary[:-2] + "12", {}, {})
            try:
                self.assertFalse(overlap.wait(0.12))
            finally:
                release.set()
            self.assertEqual([first.result(), second.result()], [{"code": 200}] * 2)

    def test_source_threads_do_not_add_download_or_personal_lanes(self):
        lanes = jobs.queue_lanes()
        self.assertEqual(lanes.count("source"), 2)
        self.assertEqual(lanes.count("mirror"), 1)
        self.assertEqual(lanes.count("download"), 2)
        self.assertEqual(lanes.count("export"), 1)
        with patch.dict(os.environ, {"ARCHIVE_SOURCE_WORKERS": "999"}):
            self.assertEqual(jobs.queue_lanes().count("source"), 28)
