"""Public fallback tests. All provider requests use deterministic fixtures."""

from unittest import TestCase
from unittest.mock import patch

from worker import sources
from worker.media import UpstreamError

MIRROR = "https://mirror.example.org"


def post(pid="10", uid="9", **kwargs):
    return {"id": pid, "author": {"id": uid, "screen_name": "folio"}, "text": "ok", **kwargs}


class PublicTimeline(TestCase):
    def setUp(self):
        self.http = self.enterContext(patch("worker.sources.request_json"))

    def test_only_a_known_nonempty_timeline_falls_back_on_a_terminal_empty_head(self):
        self.http.side_effect = [
            {"results": []},
            {"results": [], "cursor": {"bottom": "keep"}},
            {"results": []},
            {"results": []},
            {"results": [post()]},
        ]
        self.assertEqual(sources.anchored_page("9", None, None), ([], None, "replies"))
        self.assertEqual(
            sources.anchored_page("9", None, None, expect_items=True), ([], "keep", "replies")
        )
        self.assertEqual(
            sources.anchored_page("9", "keep", "replies", expect_items=True), ([], None, "replies")
        )
        rows, _, route = sources.anchored_page("9", None, None, expect_items=True)
        self.assertEqual(([r["id"] for r in rows], route), (["10"], "statuses"))
        self.assertNotIn("with_replies", self.http.call_args.args[1])

    def test_temporary_408_uses_next_listing_but_wait_or_access_denial_stops_it(self):
        self.http.side_effect = [UpstreamError(408), {"results": [post()]}]
        self.assertEqual(sources.anchored_page("9", None, None)[2], "statuses")
        for code, delay in ((408, 90), (503, 90), (429, 0), (403, 0), (401, 0)):
            self.http.reset_mock()
            self.http.side_effect = [UpstreamError(code, delay), {"results": [post()]}]
            with self.subTest(code=code), self.assertRaises(UpstreamError):
                sources.anchored_page("9", None, None)
            self.assertEqual(self.http.call_count, 1)

    def test_article_listing_uses_its_own_cursor_and_access_checks(self):
        self.http.side_effect = [
            {"results": [post(article={"content": "body"})], "cursor": {"bottom": "older"}},
            {"code": 404, "reason": "private"},
        ]
        rows, cursor, route = sources.anchored_page("9", "own", "articles")
        self.assertEqual((rows[0]["article"], cursor, route), ("body", "older", "articles"))
        self.assertEqual(
            self.http.call_args.args,
            (sources.OFFICIAL + "/2/profile/id:9/articles", {"count": 20, "cursor": "own"}, {}),
        )
        with self.assertRaises(sources.SourceError) as refusal:
            sources.anchored_page("9", None, "articles")
        self.assertEqual(refusal.exception.code, "profile_protected")

    def test_explicit_profile_denial_never_looks_like_an_absent_public_route(self):
        for reason in ("blocked", "restricted", "deleted"):
            self.http.reset_mock()
            self.http.side_effect = [{"code": 404, "reason": reason}, {"results": [post()]}]
            with self.subTest(reason=reason), self.assertRaises(sources.SourceError):
                sources.anchored_page("9", None, None)
            self.assertEqual(self.http.call_count, 1)


class PublicCooldown(TestCase):
    def test_success_can_still_request_a_pause_without_blocking_other_anonymous_work(self):
        with (
            patch.dict("os.environ", {"FXEMBED_SECONDARY_ORIGIN": MIRROR}),
            patch("worker.sources._pause_until", 0),
            patch("worker.sources.pace"),
            patch(
                "worker.sources._request_json",
                return_value={"results": [post()], "retry_after": 40},
            ) as wire,
        ):
            self.assertEqual(sources.anchored_page("9", None, None)[0][0]["id"], "10")
            with self.assertRaises(UpstreamError) as wait:
                sources.public_profile("folio", official_only=True)
            self.assertEqual(wait.exception.status, 429)
            self.assertEqual(wire.call_count, 1)
            wire.return_value = {"profile": {"id": "15", "screen_name": "other"}}
            self.assertEqual(sources.public_profile("other", secondary_only=True)["id"], "15")
            self.assertEqual(wire.call_count, 2)

    def test_body_deadline_blocks_alternate_routes_even_without_http_retry_header(self):
        for code in (200, 503):
            with (
                self.subTest(code=code),
                patch.dict("os.environ", {"FXEMBED_SECONDARY_ORIGIN": MIRROR}),
                patch("worker.sources._pause_until", 0),
                patch("worker.sources.pace"),
                patch("worker.sources.urllib3.PoolManager") as pool,
            ):
                transport = pool.return_value.__enter__.return_value.request
                response = transport.return_value.__enter__.return_value
                response.status = code
                response.headers = {}
                response.read.return_value = b'{"code":503,"retryAfter":45}'
                with self.assertRaises(UpstreamError) as err:
                    sources.anchored_page("9", None, None)
                self.assertEqual((err.exception.status, err.exception.retry_after), (503, 45))
                with self.assertRaises(UpstreamError) as wait:
                    sources.public_profile("folio", official_only=True)
                self.assertEqual(wait.exception.status, 429)
                self.assertEqual(transport.call_count, 1)


class PublicPost(TestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", {"FXEMBED_SECONDARY_ORIGIN": MIRROR}))
        self.http = self.enterContext(patch("worker.sources.request_json"))

    def test_explicit_mirror_preference_never_overrides_a_cursor(self):
        conversation = sources.Conversation(prefer_mirror=True)
        self.http.return_value = {"status": post(), "replies": []}
        sources.fetch_page("fxembed", "status", "10", None, conversation=conversation)
        self.assertTrue(conversation.mirror)
        self.assertTrue(self.http.call_args.args[0].startswith(MIRROR))
        for issuer in (True, False):
            conversation.mirror = issuer
            sources.fetch_page("fxembed", "status", "10", "cursor", conversation=conversation)
            expected = MIRROR if issuer else sources.OFFICIAL
            self.assertTrue(self.http.call_args.args[0].startswith(expected))
            self.assertEqual(self.http.call_args.args[1]["cursor"], "cursor")

    def test_mirror_first_obeys_denials_and_never_repeats_a_missing_conversation(self):
        for denial in (UpstreamError(401), UpstreamError(403), UpstreamError(429),
                       UpstreamError(500, 90), {"code": 403}, {"code": 429}):
            self.http.reset_mock()
            self.http.side_effect = [denial, {"status": post()}]
            with self.assertRaises(UpstreamError) as failure:
                sources.fetch_page("fxembed", "status", "10", None,
                                   conversation=sources.Conversation(prefer_mirror=True))
            self.assertEqual(failure.exception.provider, "fxembed_mirror")
            self.http.assert_called_once()
        for error in (UpstreamError(500), UpstreamError(404), TimeoutError()):
            self.http.reset_mock()
            self.http.side_effect = [error, {"status": post(replies=3)}]
            conversation = sources.Conversation(prefer_mirror=True)
            sources.fetch_page("fxembed", "status", "10", None, conversation=conversation)
            self.assertFalse(conversation.mirror)
            self.assertEqual(self.http.call_count, 2)
            self.assertTrue(self.http.call_args_list[0].args[0].startswith(MIRROR))
            self.assertTrue(self.http.call_args.args[0].startswith(sources.OFFICIAL))

    def test_empty_missing_or_malformed_conversation_tries_anonymous_equivalent_first(self):
        for empty in (
            UpstreamError(404),
            {"code": 204},
            {"code": 200, "status": None},
            {"status": post(author={})},
            sources.SourceError("Bad JSON", "invalid_response", retryable=True),
        ):
            with self.subTest(empty=empty):
                self.http.reset_mock()
                self.http.side_effect = [
                    empty,
                    {
                        "status": post(),
                        "replies": [post("11", "42", replying_to={"status": "10"})],
                        "cursor": {"bottom": "belongs-to-mirror"},
                    },
                ]
                c = sources.Conversation()
                items, cursor = sources.fetch_page("fxembed", "status", "10", None, conversation=c)
                self.assertEqual(
                    ([i["id"] for i in items], cursor), (["10", "11"], "belongs-to-mirror")
                )
                self.assertTrue(c.mirror)
                self.assertEqual(self.http.call_args.args[0], MIRROR + "/2/conversation/10")
                self.assertEqual(self.http.call_count, 2)

    def test_mirror_tombstone_never_marks_a_post_deleted(self):
        self.http.return_value = {"code": 404, "reason": "deleted", "id": "10"}
        with self.assertRaises(sources.SourceError) as failure:
            sources.fetch_page(
                "fxembed", "status", "10", None,
                conversation=sources.Conversation(prefer_mirror=True),
            )
        self.assertEqual(failure.exception.provider, "fxembed_mirror")
        self.assertEqual(failure.exception.code, "invalid_response")
        self.http.assert_called_once()

    def test_access_or_wait_on_second_origin_cannot_trigger_further_fallback(self):
        for denial in [
            {"status": {"id": "10", "type": "tombstone", "reason": "protected"}},
            {"code": 401},
            UpstreamError(429),
            UpstreamError(503, 60),
        ]:
            with self.subTest(denial=denial):
                self.http.reset_mock()
                self.http.side_effect = [UpstreamError(503), denial, {"status": post()}]
                with self.assertRaises((sources.SourceError, UpstreamError)):
                    sources.fetch_page("fxembed", "status", "10", None)
                self.assertEqual(self.http.call_count, 2)

    def test_mirror_first_can_complete_omitted_comments_without_repeating_a_valid_cursor(self):
        for bottom in (None, "guest-page"):
            self.http.reset_mock()
            self.http.side_effect = [
                {"status": post(replies=3, text="guest"), "cursor": {"bottom": bottom}},
                {"status": post(), "replies": [post("11", replying_to={"status": "10"})],
                 "cursor": {"bottom": "official-page"}},
            ]
            conversation = sources.Conversation(prefer_mirror=True)
            items, cursor = sources.fetch_page("fxembed", "status", "10", None, conversation=conversation)
            self.assertEqual(items[0]["text"], "guest")
            self.assertEqual([r["id"] for r in items], ["10"] if bottom else ["10", "11"])
            self.assertEqual(cursor, bottom or "official-page")
            self.assertEqual(conversation.mirror, bool(bottom))
            self.assertEqual(self.http.call_count, 1 if bottom else 2)

    def test_missing_comment_array_can_use_mirror_but_never_discard_the_primary_post(self):
        original = {"status": post(replies=1, text="full origin text")}
        for mirror in (
            UpstreamError(404),
            {"status": {"type": "tombstone", "id": "10", "reason": "deleted"}},
            {"status": post(uid="99"), "replies": [post("11", replying_to={"status": "10"})]},
            {"status": post(), "replies": [post("11", replying_to={"status": "10"})]},
        ):
            self.http.reset_mock()
            self.http.side_effect = [original, mirror]
            c = sources.Conversation()
            items, _ = sources.fetch_page("fxembed", "status", "10", None, conversation=c)
            self.assertEqual(items[0]["text"], "full origin text")
            expected = (
                isinstance(mirror, dict) and mirror["status"].get("author", {}).get("id") == "9"
            )
            self.assertEqual([i["id"] for i in items], ["10", "11"] if expected else ["10"])
            self.assertEqual(c.mirror, expected)
            self.assertEqual(self.http.call_count, 2)

    def test_thread_recovers_only_the_target_authors_connected_descendants(self):
        self.http.side_effect = [
            UpstreamError(404),
            UpstreamError(404),
            UpstreamError(404),
            {
                "status": post(replies=4),
                "thread": [
                    post("12", replying_to={"status": "11"}),
                    post("11", replying_to={"status": "10"}),
                    post("13", "42", replying_to={"status": "10"}),
                    post("14", replying_to={"status": "13"}),
                    post("15", replying_to={"status": "10"}, recommended=True),
                    post("16", replying_to={"status": "50"}),
                ],
                "cursor": {"bottom": "not-for-conversation"},
            },
        ]
        c = sources.Conversation()
        with patch.dict("os.environ", {"FXEMBED_SECONDARY_ORIGIN": ""}):
            items, cursor = sources.fetch_page("fxembed", "status", "10", None, conversation=c)
        self.assertEqual(self.http.call_args.args, (sources.OFFICIAL + "/2/thread/10", {}, {}))
        self.assertEqual([i["id"] for i in items], ["10", "11", "12"])
        self.assertEqual(c.replies, {"11": "10", "12": "11"})
        self.assertFalse(c.has_replies)
        self.assertIsNone(cursor)

    def test_thread_access_checks_use_the_exact_focal_post(self):
        with self.assertRaises(sources.SourceError) as blocked:
            sources.check_visibility(
                "/2/thread/10", {"code": 403, "reason": "protected", "id": "10"}
            )
        self.assertEqual(blocked.exception.code, "post_protected")

    def test_malformed_cursor_page_does_not_cross_routes_or_hosts(self):
        c = sources.Conversation(mirror=True)
        self.http.side_effect = [{"code": 204}, {"status": post()}]
        with self.assertRaises(sources.SourceError):
            sources.fetch_page("fxembed", "status", "10", "cursor", conversation=c)
        self.assertEqual(self.http.call_args.args[0], MIRROR + "/2/conversation/10")
        self.assertEqual(self.http.call_count, 1)

    def test_service_wide_outage_retains_the_dual_host_attempt_budget(self):
        self.http.side_effect = UpstreamError(503)
        with self.assertRaises(UpstreamError) as caught:
            sources.fetch_page("fxembed", "status", "10", None)
        self.assertEqual(caught.exception.status, 503)
        self.assertLessEqual(self.http.call_count, 6)
        self.assertTrue(any(c.args[0].endswith("/2/thread/10") for c in self.http.call_args_list))

    def test_final_ranking_can_recover_a_contradictory_empty_comment_page(self):
        self.http.side_effect = [
            {"status": post(replies=1), "replies": [], "cursor": {"bottom": None}},
            {
                "status": post(),
                "replies": [post("11", "42", replying_to={"status": "10"})],
                "cursor": {"bottom": "mirror-older"},
            },
        ]
        c = sources.Conversation(ranking="recency")
        items, cursor = sources.fetch_page("fxembed", "status", "10", None, conversation=c)
        self.assertEqual([i["id"] for i in items], ["10", "11"])
        self.assertTrue(c.mirror)
        self.assertEqual(cursor, "mirror-older")
