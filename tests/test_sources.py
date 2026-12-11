import unittest
from unittest.mock import patch

from worker.sources import SourceError, fetch_page


class SourceTest(unittest.TestCase):
    def test_public_timeline_and_quote(self):
        status = {
            "type": "status",
            "id": "123",
            "author": {"id": "100", "screen_name": "folio", "name": "Folio"},
            "text": "你好",
            "created_timestamp": 123456,
            "quote": {"id": "456", "type": "tombstone"},
            "media": {"all": [{"type": "photo", "url": "https://pbs.twimg.com/media/test.png"}]},
        }
        with patch(
            "worker.sources.request_json",
            return_value={"code": 200, "results": [status], "cursor": {"bottom": "b"}},
        ):
            result, cursor = fetch_page("fxembed", "timeline", "folio", None)
        self.assertEqual(cursor, "b")
        self.assertEqual(
            (result[0]["id"], result[0]["quoteId"], len(result[0]["media"])), ("123", "456", 1)
        )

    def test_fallback_empty_page_and_cursor(self):
        with (
            patch.dict("os.environ", {"TWITTERAPI_IO_KEY": "test"}),
            patch(
                "worker.sources.request_json",
                return_value={"data": {"tweets": []}, "has_next_page": True, "next_cursor": "b"},
            ),
        ):
            self.assertEqual(fetch_page("twitterapi", "timeline", "folio", "a"), ([], "b"))
        with (
            patch.dict("os.environ", {"TWITTERAPI_IO_KEY": "test"}),
            patch("worker.sources.request_json", return_value={"data": {}, "has_next_page": False}),
        ):
            with self.assertRaises(SourceError):
                fetch_page("twitterapi", "timeline", "folio", "a")
