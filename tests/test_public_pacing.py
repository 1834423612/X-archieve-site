"""Synthetic clocks and offline HTTP responses exercise the real public reader."""

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest import TestCase
from unittest.mock import patch

from worker import jobs, sources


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
            self.assertGreaterEqual(round(self.now - 106, 4), 60)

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

    def test_same_host_requests_cannot_overlap_before_headers_arrive(self):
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
            self.assertEqual(jobs.queue_lanes().count("source"), 2)
