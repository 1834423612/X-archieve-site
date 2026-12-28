from contextlib import nullcontext
from unittest import TestCase
from unittest.mock import patch

from worker.api import app
from worker.database import connect
from worker.ingest import ingest_page


class ApiTests(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.mock = patch("worker.api.connect", return_value=nullcontext(self.db))
        self.mock.start()
        self.addCleanup(self.mock.stop)
        from tempfile import TemporaryDirectory

        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict("os.environ", {"ARCHIVE_JOURNAL_DIR": temp.name})
        env.start()
        self.addCleanup(env.stop)
        self.client = app.test_client()
        self.post = {
            "id": "912",
            "author": {"id": "999", "name": "Test", "handle": "testfolio"},
            "text": "星海 archive",
            "createdAt": "2025-01-01T01:02:00Z",
        }
        ingest_page(self.db, {"posts": [self.post]})

    def test_mark_does_not_wait_for_unrelated_archive_writer(self):
        from worker.ingest import guard
        self.db.rollback()
        self.db.execute("INSERT INTO posts(post_id) VALUES ('912')")
        self.db.execute("INSERT INTO marks(post_id) VALUES ('912')")
        with connect() as writer:
            guard(writer)
            self.db.execute("SET LOCAL lock_timeout='250ms'")
            res = self.client.put("/api/posts/912/marks", json={"liked": True})
            self.assertEqual(res.status_code, 200)
            self.assertTrue(res.json["liked"])

    def test_reader_search_collections_and_exclusion(self):
        for url in (
            "/api/feed?q=星海",
            "/api/feed?author=testfolio",
            "/api/posts/912",
            "/api/accounts/999",
        ):
            self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.client.get("/api/feed?q=星海").json["posts"][0]["id"], "912")
        self.assertEqual(self.client.put("/api/posts/912/marks", json={"liked": True}).status_code, 200)
        self.assertEqual(self.client.get("/api/feed?collection=liked").json["posts"][0]["id"], "912")
        self.assertEqual(self.client.delete("/api/posts/912").status_code, 200)
        self.assertEqual(self.client.get("/api/posts/912").status_code, 404)

    @patch.dict(
        "os.environ",
        {"ARCHIVE_TAILSCALE_HOSTS": "100.77.22.15,reader.example.ts.net,[fd7a:115c:a1e0::1234]"},
    )
    def test_tailnet_is_opt_in_for_same_origin_socket_reads_and_writes(self):
        url = "http://100.77.22.15:3000"
        self.assertEqual(self.client.get("/api/accounts", base_url=url).status_code, 403)
        with patch.dict("os.environ", {"ARCHIVE_API_SOCKET": "/tmp/example.sock"}):
            for origin in (
                url,
                "http://reader.example.ts.net:3000",
                "http://[fd7a:115c:a1e0::1234]:3000",
            ):
                self.assertEqual(self.client.get("/api/accounts", base_url=origin).status_code, 200)
                res = self.client.put(
                    "/api/posts/912/marks",
                    base_url=origin,
                    headers={"Origin": origin},
                    json={"liked": True},
                )
                self.assertEqual(res.status_code, 200)
            for bad in (
                "http://100.77.22.16:3000",
                "http://reader.example.ts.net:4444",
                "http://evil.test",
            ):
                self.assertEqual(self.client.get("/api/accounts", base_url=bad).status_code, 403)
            for bad in (
                "http://evil.test",
                "http://localhost:3000",
                "http://reader.example.ts.net:3000",
            ):
                res = self.client.get("/api/accounts", base_url=url, headers={"Origin": bad})
                self.assertEqual(res.status_code, 403)
            with patch.dict("os.environ", {"ARCHIVE_PASSWORD": "fixture"}):
                self.assertEqual(self.client.get("/api/accounts", base_url=url).status_code, 401)

    def test_origin_and_unknown_handles(self):
        self.assertEqual(
            self.client.get("/api/status", headers={"Host": "other.test"}).status_code, 403
        )
        self.assertEqual(
            self.client.post(
                "/api/targets", json={"handle": "ok"}, headers={"Origin": "https://evil.test"}
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post("/api/capture", json={"url": "https://bad.test/status/123"}).status_code,
            400,
        )
        self.assertEqual(self.client.get("/api/accounts/unknown").status_code, 404)
