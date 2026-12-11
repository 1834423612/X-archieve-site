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

    def test_origin_and_unknown_handles(self):
        self.assertEqual(self.client.get("/api/status", headers={"Host": "other.test"}).status_code, 403)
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
