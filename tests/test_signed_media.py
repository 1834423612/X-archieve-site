import hashlib
import hmac
import unittest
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
        from urllib.parse import parse_qs, urlsplit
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
            self.assertEqual(query["X-Amz-Expires"], ["900"])
            self.assertEqual(query["X-Amz-SignedHeaders"], ["host"])
            self.assertEqual(query["response-cache-control"], ["private, must-revalidate"])
            self.assertIn("response-expires", query)
            now.return_value += 179
            second = self.client.get(path, headers={"Range": "bytes=10-"})
            self.assertEqual(first.location, second.location)
            self.assertEqual(self.read.call_count, 2)
            now.return_value += 122
            self.assertNotEqual(first.location, self.client.get(path).location)
            self.assertEqual(self.client.head(path).status_code, 200)
            with patch.dict("os.environ", R2_READ_MODE="worker"):
                self.assertTrue(self.client.get(path).location.startswith(self.url + "/"))
            with patch.dict("os.environ", R2_READ_MODE="proxy"), patch("worker.api.open_object") as opened:
                opened.return_value.read.return_value = b""
                self.assertIsNone(self.client.get(path).location)
            self.read.return_value = None
            self.assertEqual(self.client.get(path).status_code, 404)
