import unittest
from unittest.mock import patch

from worker.media import UpstreamError
from worker.sources import (
    PartialPage,
    SourceError,
    anchored_page,
    fetch_page,
    public_profile,
)


class ProviderValidation(unittest.TestCase):
    def test_malformed_url_in_display_text_does_not_drop_the_page_or_leak_into_evidence(self):
        text = "https://example.com：后面是正文"
        page = {
            "results": [{
                "id": "77", "text": text,
                "author": {"id": "9", "screen_name": "reader"},
                "extra": "https://[invalid?signature=private",
            }],
            "cursor": {"bottom": "next"},
        }
        with patch("worker.sources.request_json", return_value=page):
            rows, cursor = fetch_page("fxembed", "timeline", "id:9", "page", profile="media")
        self.assertEqual(cursor, "next")
        self.assertEqual(rows[0]["text"], text)
        self.assertIsNone(rows[0]["_evidence"]["extra"])
        self.assertNotIn("private", str(rows[0]["_evidence"]))

    def test_unavailable_first_listing_can_fall_back_but_cursor_is_not_portable(self):
        with patch("worker.sources.request_json", side_effect=[{}, {"results": []}]) as request:
            self.assertEqual(anchored_page("9", None, None), ([], None, "statuses"))
            self.assertEqual(request.call_count, 2)
        with patch("worker.sources.request_json", return_value={"code": "invalid"}) as request:
            with self.assertRaises(SourceError) as error:
                anchored_page("9", "old", "replies")
            self.assertEqual(error.exception.code, "invalid_response")
            self.assertTrue(error.exception.retryable)
            self.assertEqual(request.call_count, 1)

    def test_protected_or_mismatched_owners_never_use_another_profile_origin(self):
        for name, fields, code in [
            ("sample", {"protected": True}, "profile_protected"),
            ("someone", {}, "profile_mismatch"),
        ]:
            with (
                self.subTest(code=code),
                patch.dict("os.environ", {"FXEMBED_PROFILE_ORIGIN": "https://fx.example.org"}),
                patch(
                    "worker.sources.request_json",
                    return_value={"profile": {"id": "9", "screen_name": name, **fields}},
                ) as request,
                self.assertRaises(SourceError) as error,
            ):
                public_profile("sample")
            self.assertEqual(error.exception.code, code)
            self.assertEqual(request.call_count, 1)

    def test_bad_cursor_keeps_valid_posts_and_does_not_advance_to_a_different_feed(self):
        row = {"id": "8", "author": {"id": "9"}, "text": "verified"}
        with (
            patch(
                "worker.sources.request_json",
                return_value={"results": [row], "cursor": {"bottom": [3]}},
            ) as request,
            self.assertRaises(PartialPage) as caught,
        ):
            anchored_page("9", None, None)
        self.assertEqual([item["id"] for item in caught.exception.items], ["8"])
        self.assertEqual(caught.exception.failures[0][-1], "invalid_cursor")
        self.assertEqual(request.call_count, 1)

    def test_retry_after_http_date_rounds_up_and_prevents_status_route_switch(self):
        with (
            patch("worker.sources.pace"),
            patch("worker.sources._pause_until", {}),
            patch("worker.sources.time.time", return_value=0.9),
            patch("worker.sources.urllib3.PoolManager") as factory,
        ):
            request = factory.return_value.__enter__.return_value.request
            response = request.return_value.__enter__.return_value
            response.status = 503
            response.headers = {"Retry-After": "Thu, 01 Jan 1970 00:00:11 GMT"}
            with self.assertRaises(UpstreamError) as error:
                fetch_page("fxembed", "status", "33", None)
            self.assertEqual(error.exception.retry_after, 11)
            self.assertEqual(request.call_count, 1)
