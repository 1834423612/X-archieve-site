import unittest
from contextlib import nullcontext
from unittest.mock import patch

import test_api


class OrganizeTest(unittest.TestCase):
    def setUp(self):
        test_api.ApiTests.setUp(self)
        connection = patch("worker.organize.connect", return_value=nullcontext(self.db))
        connection.start()
        self.addCleanup(connection.stop)

    def test_collection_upload_and_batch_exclusion(self):
        payload = 'window.YTD.like.part0 = [{"like":{"tweetId":"913","fullText":"old saved text"}}];'
        self.assertEqual(
            self.client.post("/api/import-collection", json={"text": payload}).status_code, 200
        )
        self.assertEqual(self.client.get("/api/feed?collection=liked").json["posts"][0]["id"], "913")
        response = self.client.post("/api/organize/delete", json={"ids": ["912", "913"]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            {r["id"] for r in self.client.get("/api/organize").json["exclusions"]}, {"912", "913"}
        )
