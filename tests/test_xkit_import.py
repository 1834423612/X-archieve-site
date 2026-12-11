import json
import unittest

import test_api


class XkitImportTest(unittest.TestCase):
    setUp = test_api.ApiTests.setUp

    def test_unmodified_stdout_records_sources_and_preserves_unknown_identity(self):
        channel = "fxembed-statuses(with_replies=1)"
        data = {
            "handle": "sample",
            "channel": channel,
            "posts": [
                {
                    "id": "559100000000000001",
                    "author": {"id": "559", "screen_name": "sample", "name": "样本"},
                    "text": "可用原文",
                    "quote": {"id": "550", "type": "tombstone"},
                    "media": {"photos": [{"url": "https://pbs.twimg.com/media/fixture.png"}]},
                }
            ],
        }
        raw = json.dumps(data) + "\n[xkit] channel=" + channel + " elapsed=1.2s\n"
        result = self.client.post("/api/import", json={"xkitFile": raw})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json["saved"], 1)
        record = self.client.get("/api/posts/559100000000000001").json["post"]
        self.assertEqual(record["quoteId"], "550")
        self.assertEqual(record["author"]["handle"], "sample")
        self.assertEqual(record["media"][0]["url"], None)
        self.assertEqual(
            self.db.execute(
                "SELECT provider FROM source_records WHERE post_id='559100000000000001'"
            ).fetchone()["provider"],
            "muse-xkit-fxembed",
        )
        self.assertEqual(
            self.client.post("/api/import", json={"xkitFile": raw + "arbitrary command"}).status_code,
            400,
        )
        rss = {
            "channel": "rsshub-twitter-user",
            "handle": "missing",
            "posts": [
                {
                    "id": "5599",
                    "text": "摘要",
                    "author": {"screen_name": "missing"},
                    "created_at": "Mon, 02 Nov 2026 10:00:00 GMT",
                }
            ],
        }
        self.assertEqual(self.client.post("/api/import", json=rss).json["saved"], 1)
        self.assertIsNone(self.client.get("/api/posts/5599").json["post"]["author"]["id"])

    def test_invalid_record_reports_its_position_in_a_file(self):
        channel = "fxembed-statuses(with_replies=1)"
        data = {
            "handle": "example",
            "channel": channel,
            "posts": [{"id": "710", "author": ["invalid-profile"]}],
        }
        response = self.client.post("/api/import", json=data)
        self.assertEqual(response.status_code, 400)
        self.assertIn("710", response.json["error"])
        malformed = '{"channel":["bad"],"posts":[]}\n[xkit] channel=abc elapsed=1.0s'
        self.assertEqual(self.client.post("/api/import", json={"xkitFile": malformed}).status_code, 400)

    def test_rss_feed_can_contain_an_entry_without_a_post_id(self):
        data = {
            "handle": "sample",
            "channel": "rsshub-twitter-user",
            "posts": [
                {"id": "", "url": "https://example.org/", "text": "RSS notice"},
                {"id": "714", "text": "retained RSS post"},
            ],
        }
        self.assertEqual(
            self.client.post("/api/import", json=data).json,
            {"saved": 1, "excluded": 0, "unidentified": 1},
        )
        self.assertEqual(self.client.get("/api/posts/714").json["post"]["text"], "retained RSS post")
