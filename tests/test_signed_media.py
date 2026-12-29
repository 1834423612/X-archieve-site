import hashlib
import hmac
import unittest
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qs, urlsplit
from contextlib import nullcontext
from unittest.mock import patch

from worker.api import app


class SignedMediaTest(unittest.TestCase):
    def setUp(self):
        self.url = "https://media.example.org"
        self.key = "objects/ab/" + "ab" * 32 + "/" + "12" * 16
        self.replica = {
            "backend": "r2",
            "location_key": self.key,
            "storage_name": "private",
            "content_type": "video/mp4",
            "size_bytes": 38,
        }
        self.enterContext(
            patch.dict(
                "os.environ",
                {
                    "R2_SIGNED_ORIGIN": self.url,
                    "R2_SIGNING_SECRET": "k" * 64,
                    "R2_BUCKET": "private",
                },
                clear=True,
            )
        )
        self.enterContext(patch("worker.api.connect", return_value=nullcontext(None)))
        self.enterContext(patch("worker.site_auth.current_user", return_value={"id":1,"role":"admin"}))
        self.read = self.enterContext(patch("worker.api.readable", return_value=self.replica))
        self.client = app.test_client()

    def test_only_verified_objects_and_private_reader_can_redirect(self):
        with patch("time.time", return_value=1800000000):
            result = self.client.get("/api/media/12?signed=1", headers={"Range": "bytes=3-7"})
        self.assertEqual(result.status_code, 307)
        url = self.url + "/" + self.key
        mac = hmac.new(b"k" * 64, (url + "\n1800000900").encode(), hashlib.sha256).hexdigest()
        self.assertEqual(result.location, url + "?expires=1800000900&sig=" + mac)
        self.assertIn("no-store", result.cache_control.to_header())
        self.read.return_value = None
        self.assertEqual(self.client.head("/api/media/12").status_code, 404)
        with patch.dict("os.environ", {"ARCHIVE_PASSWORD": "private"}):
            self.assertEqual(self.client.get("/api/media/12").status_code, 401)

    def test_proxy_fallback_and_bad_config(self):
        self.assertEqual(self.client.head("/api/media/12?proxy=1&signed=1").status_code, 200)
        for origin in (
            "",
            "http://bad",
            "https://foo@host",
            "https://host/path",
            "https://host#frag",
        ):
            with patch.dict("os.environ", {"R2_SIGNED_ORIGIN": origin}):
                self.assertEqual(self.client.head("/api/media/12?signed=1").status_code, 200)

        for change in (
            {"storage_name": "another"},
            {"backend": "local"},
            {"location_key": "../bad"},
        ):
            self.read.return_value = {**self.replica, **change}
            self.assertEqual(self.client.head("/api/media/12?signed=1").status_code, 200)

    def test_direct_r2_read_reuses_one_link_but_rechecks_access_and_signs_only_get(self):
        config = {"R2_ACCOUNT_ID": "a"*32, "R2_ACCESS_KEY_ID": "b"*32, "R2_SECRET_ACCESS_KEY": "c"*64,
                  "ARCHIVE_STORAGE": "r2"}
        with patch.dict("os.environ", config), patch("worker.signed_media.time.time", return_value=1800000000) as now:
            path = "/api/media/12?signed=1"
            first = self.client.get(path)
            self.assertEqual(first.status_code, 307)
            self.assertIn("no-store", first.headers["Cache-Control"])
            url = urlsplit(first.location)
            self.assertEqual(url.hostname, "a"*32 + ".r2.cloudflarestorage.com")
            self.assertEqual(url.path, "/private/" + self.key)
            query = parse_qs(url.query)
            self.assertEqual(query["X-Amz-Expires"], ["3600"])
            self.assertEqual(query["X-Amz-SignedHeaders"], ["host"])
            self.assertEqual(query["response-cache-control"], ["private, must-revalidate"])
            cache_until = parsedate_to_datetime(query["response-expires"][0]).timestamp()
            self.assertEqual(cache_until, now.return_value + 3540)
            now.return_value = cache_until - 1
            second = self.client.get(path, headers={"Range": "bytes=10-"})
            self.assertEqual(first.location, second.location)
            self.assertEqual(self.read.call_count, 2)
            now.return_value = cache_until
            refreshed = self.client.get(path)
            self.assertNotEqual(first.location, refreshed.location)
            self.assertEqual(self.read.call_count, 3)
            self.assertEqual(self.client.head(path).status_code, 200)
            with patch.dict("os.environ", R2_READ_MODE="worker"):
                self.assertTrue(self.client.get(path).location.startswith(self.url + "/"))
            with patch.dict("os.environ", R2_READ_MODE="proxy"), patch("worker.api.open_object") as opened:
                opened.return_value.read.return_value = b""
                self.assertIsNone(self.client.get(path).location)
            self.read.return_value = None
            self.assertEqual(self.client.get(path).status_code, 404)

    def test_direct_ttl_can_be_one_day_and_does_not_extend_on_cache_hits(self):
        config = {"R2_ACCOUNT_ID": "d"*32, "R2_ACCESS_KEY_ID": "b"*32, "R2_SECRET_ACCESS_KEY": "c"*64,
                  "ARCHIVE_STORAGE": "r2", "R2_PREVIEW_TTL_SECONDS": "86400"}
        path = "/api/media/12?signed=1"
        with patch.dict("os.environ", config), patch("worker.signed_media.time.time", return_value=1800000280) as now:
            first = self.client.get(path).location
            query = parse_qs(urlsplit(first).query)
            self.assertEqual(query["X-Amz-Expires"], ["86400"])
            self.assertEqual(parsedate_to_datetime(query["response-expires"][0]).timestamp(), now.return_value + 86340)
            now.return_value += 86339
            self.assertEqual(first, self.client.get(path).location)
            now.return_value += 1
            self.assertNotEqual(first, self.client.get(path).location)
            for value in ("0", "-1", "86401", "invalid", "9"*5000):
                with patch.dict("os.environ", R2_PREVIEW_TTL_SECONDS=value):
                    url = self.client.get(path).location
                    self.assertEqual(parse_qs(urlsplit(url).query)["X-Amz-Expires"], ["3600"])

    def test_direct_concurrent_reads_share_one_signature_per_ttl(self):
        from concurrent.futures import ThreadPoolExecutor
        from worker.signed_media import signed_url

        config = {"R2_ACCOUNT_ID": "e"*32, "R2_ACCESS_KEY_ID": "b"*32, "R2_SECRET_ACCESS_KEY": "c"*64,
                  "ARCHIVE_STORAGE": "r2"}
        with patch.dict("os.environ", config), patch("worker.signed_media.bucket_client") as factory:
            sign = factory.return_value.generate_presigned_url
            sign.return_value = "https://example.org/signed"
            with ThreadPoolExecutor(max_workers=12) as pool:
                urls = list(pool.map(signed_url, [self.replica] * 40))
            self.assertEqual(set(urls), {sign.return_value})
            self.assertEqual(sign.call_count, 1)
            with patch.dict("os.environ", R2_PREVIEW_TTL_SECONDS="900"):
                signed_url(self.replica)
                self.assertEqual(sign.call_args.kwargs["ExpiresIn"], 900)
            self.assertEqual(sign.call_count, 2)
