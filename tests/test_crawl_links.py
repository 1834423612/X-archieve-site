from unittest import TestCase

from worker.crawl import parse_batch, parse_item


class CrawlLinksTests(TestCase):
    def test_profile_tabs_become_accounts_without_sharing_parameters(self):
        for text in (
            " @Reader_1 ",
            "Reader_1",
            "x.com/Reader_1",
            "X.COM/@Reader_1/",
            "https://mobile.x.com/Reader_1/with_replies?s=21",
            "https://x.com/Reader_1/reposts",
            "https://www.twitter.com/Reader_1/articles",
            "twitter.com/Reader_1/media/?lang=zh#images",
            "www.x.com/Reader_1/highlights",
            "https://x.com/Reader_1/photo",
            "https://x.com/Reader_1/header_photo",
        ):
            with self.subTest(text=text):
                self.assertEqual(parse_item(text), ("handle", "reader_1"))

    def test_mobile_and_shared_post_links_keep_only_the_exact_decimal_id(self):
        for text in (
            "https://x.com/i/status/2136714124939694371?ref_src=twsrc%5Etfw",
            "x.com/i/web/status/2136714124939694371",
            "www.twitter.com/reader_1/statuses/2136714124939694371/",
            "mobile.twitter.com/reader_1/status/2136714124939694371/photo/4?foo=https://example.com",
            "https://x.com/reader_1/status/2136714124939694371/video/1?s=46&t=secret#part",
        ):
            with self.subTest(text=text):
                self.assertEqual(parse_item(text), ("status", "2136714124939694371"))

    def test_excludes_unrelated_routes_and_noncanonical_authorities(self):
        for text in (
            "https://x.com/messages",
            "https://x.com/messages/42",
            "x.com/search?q=reader",
            "https://x.com/lists",
            "https://x.com/i/lists/1",
            "https://x.com/reader/lists",
            "https://x.com/settings",
            "https://x.com/bookmarks",
            "https://x.com/reader/likes",
            "https://x.com/search/status/1",
            "https://x.com/reader/status/1/analytics",
            "https://x.com/reader/status/0",
            "https://x.com/reader/status/001",
            "https://x.com/reader/status/1%2Fphoto%2F1",
            "https://x.com/reader/status/1/photo/5",
            "https://x.com/reader/../media",
            "https://example.com/x.com/reader",
            "x.com.evil.test/reader",
            "https://x.com@evil.test/reader",
            "https://evil.test@x.com/reader",
            "https://x.com:443/reader",
            "http://x.com/reader",
            "https://x.c\tom/reader",
            "file:///x.com/reader",
            "javascript:x.com/reader",
            "https://x.com\\@evil.test/reader",
            "//x.com/reader",
            "https://x.com/reader?x=1 @another",
        ):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_item(text)

    def test_mixed_batch_keeps_input_order_and_rejects_bad_rows_atomically(self):
        text = " x.com/reader/media?s=share\n\n@another\nx.com/i/status/73 "
        self.assertEqual(
            parse_batch(text), [("handle", "reader"), ("handle", "another"), ("status", "73")]
        )
        with self.assertRaisesRegex(ValueError, "第 5 行"):
            parse_batch(text + "\nhttps://x.com/messages")
