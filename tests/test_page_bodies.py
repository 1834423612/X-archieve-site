"""Transport-level cutoffs without making an actual HTTP request."""

import gzip
from io import BytesIO
from unittest import TestCase
from unittest.mock import patch

import urllib3

from worker import source_manager, sources
from worker.media import UpstreamError


class PageBodies(TestCase):
    def request(self, response):
        with patch("worker.sources.urllib3.PoolManager") as client, patch("worker.sources.pace"):
            http = client.return_value.__enter__.return_value.request
            http.return_value = response
            try:
                return sources.request_json(sources.OFFICIAL + "/2/profile/folio", {}, {})
            finally:
                self.assertEqual(http.call_count, 1)

    def test_partial_denial_does_not_become_a_retryable_network_failure(self):
        for code in (401, 403, 410, 429):
            with self.subTest(code=code), patch.object(sources, "_pause_until", {}):
                response = urllib3.response.HTTPResponse(
                    body=BytesIO(b"{"), preload_content=False, status=code, headers={"Content-Length": "101"}
                )
                with self.assertRaises(UpstreamError) as caught:
                    self.request(response)
                self.assertEqual(caught.exception.status, code)
                self.assertFalse(sources.can_try_alternative(caught.exception))
                self.assertTrue(response.closed)

    def test_small_chunks_and_compressed_body_return_exact_bytes_up_to_the_bound(self):
        raw = b"abcd" * 200_000
        for payload, headers in ((raw, {}), (gzip.compress(raw), {"Content-Encoding": "gzip"})):
            for limit in (19, len(raw), len(raw) + 1):
                with self.subTest(limit=limit, encoding=headers), urllib3.response.HTTPResponse(
                    body=BytesIO(payload), preload_content=False, headers=headers
                ) as response:
                    body = source_manager.read_body(response, limit, source_manager.monotonic())
                    self.assertEqual(body, raw[:limit])

    def test_trickle_times_out_even_when_no_individual_read_times_out(self):
        class SlowStream(BytesIO):
            def read1(self, amount):
                now[0] += 25.0
                return super().read1(1)

        now = [0.0]
        response = urllib3.response.HTTPResponse(
            body=SlowStream(b'{"code":200,"ok":true}'), status=200, preload_content=False
        )
        with (patch("worker.source_manager.monotonic", side_effect=lambda: now[0]),
              self.assertRaises(TimeoutError)):
            self.request(response)
        self.assertLessEqual(now[0], 100)
        self.assertTrue(response.closed)
