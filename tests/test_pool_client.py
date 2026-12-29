"""Synthetic fallback responses and temporary files only. Never load real service credentials."""

import json
import os
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from worker import pool_client, provider_limit, sources
from worker.database import connect
from worker.ingest import digest
from worker.media import UpstreamError

MIRROR = "https://mirror.example.org"
POOL = "https://fxtw-pool.kjch.net"
TOKEN = "a" * 64
PROFILE = {"id": "9", "screen_name": "folio"}
POST = {"id": "10", "author": PROFILE, "text": "example", "replies": 2}
REPLY = {**POST, "id": "11", "replying_to": {"status": "10"}}


def response(status=200, data=None, headers=None):
    result = Mock(status=status, headers=headers or {})
    result.read.return_value = json.dumps(data or {}).encode()
    return nullcontext(result)


class PoolPacing(TestCase):
    def test_pool_has_its_own_spacing_and_preserves_longer_deadlines(self):
        with (
            patch.dict(os.environ, {"ARCHIVE_MIRROR_INTERVAL": "6"}),
            patch("worker.sources._next_request", {}) as deadlines,
            patch("worker.sources.time.monotonic", return_value=10),
            patch("worker.sources.time.sleep") as sleep,
        ):
            sources.pace(POOL + "/2/profile/folio")
            sources.pace(MIRROR + "/2/profile/folio")
            self.assertAlmostEqual(deadlines["fxtw-pool.kjch.net"], 10.3)
            self.assertEqual(deadlines["mirror.example.org"], 16)
            deadlines["fxtw-pool.kjch.net"] = 18
            sources.pace(POOL + "/2/profile/folio")
            sleep.assert_called_once_with(8)


class PoolClient(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(pool_client, "ROOT", root))
        self.state = root / ".state" / "fx-pool"
        self.state.mkdir(parents=True, mode=0o700)
        self.token = self.state / "service-token"
        self.token.write_text(TOKEN + "\n")
        self.token.chmod(0o600)
        self.access = self.state / "access.json"
        self.enabled = self.state / "enabled"
        self.enterContext(patch.dict(os.environ, {"FXEMBED_SECONDARY_ORIGIN": MIRROR}))
        os.environ.pop("FXEMBED_POOL_ORIGIN", None)
        self.enterContext(patch("worker.sources._pause_until", {}))
        self.enterContext(patch("worker.sources.pace"))
        self.enterContext(
            patch("worker.provider_limit.official_gate")
        ).enter.return_value = 0
        pool = self.enterContext(patch("worker.sources.urllib3.PoolManager"))
        self.http = pool.return_value.__enter__.return_value.request

    def profile(self):
        return sources.public_profile("folio", secondary_only=True)

    def test_enabled_checks_only_the_activation_marker_or_explicit_origin(self):
        with patch.object(pool_client, "_secret", side_effect=AssertionError("read")):
            self.assertFalse(pool_client.enabled())
            self.enabled.touch()
            self.assertTrue(pool_client.enabled())
            for origin, enabled in (
                ("", False),
                ("https://other.example", False),
                (POOL, True),
            ):
                with patch.dict(os.environ, {"FXEMBED_POOL_ORIGIN": origin}):
                    self.assertEqual(pool_client.enabled(), enabled)
            self.enabled.unlink()
            self.enabled.symlink_to(self.token)
            self.assertFalse(pool_client.enabled())

    def test_primary_does_not_use_anonymous_profiles_health_or_cursors(self):
        self.enabled.touch()
        self.http.side_effect = [
            response(data={"user": PROFILE}),
            *[
                response(
                    data={
                        "results": [POST, {**POST, "id": "22", "author": {"id": "12"}}],
                        "cursor": {"bottom": "discard"},
                    }
                )
                for _ in range(3)
            ],
        ]
        with (
            patch.dict(os.environ, {"FXEMBED_SECONDARY_ORIGIN": ""}),
            patch(
                "worker.sources.route_health.watch",
                side_effect=AssertionError("anonymous route"),
            ),
            sources.pool_primary(),
        ):
            self.assertEqual(sources.public_profile("folio"), PROFILE)
            for variant in ("replies", "statuses", "media"):
                items, cursor = sources.fetch_page(
                    "fxembed", "timeline", "id:9", None, profile=variant, secondary=True
                )
                self.assertEqual(
                    ([item["id"] for item in items], cursor), (["10"], None)
                )
        self.assertEqual(
            [c.args[1].rstrip("?") for c in self.http.call_args_list],
            [
                POOL + "/2/profile/folio",
                POOL + "/2/profile/id:9/statuses?count=20&with_replies=true",
                POOL + "/2/profile/id:9/statuses?count=20",
                POOL + "/2/profile/id:9/media?count=20",
            ],
        )
        self.assertTrue(
            all(
                c.kwargs["headers"].get("Authorization") == "Bearer " + TOKEN
                for c in self.http.call_args_list
            )
        )

    def test_primary_conversation_is_a_single_verified_page(self):
        self.enabled.touch()
        for count, extra, partial in (
            (1, {}, False),
            (2, {}, False),
            (None, {}, False),
            (0, {"cursor": {"top": "newer-only"}}, False),
            (1, {"cursor": {"bottom": "  "}}, False),
            (1, {"next_cursor": 123}, False),
            (1, {"has_next_page": "false"}, False),
            (1, {"partial": True}, True),
            (1, {"cursor": {"bottom": "discard"}}, True),
            (1, {"next_cursor": "discard"}, True),
            (1, {"has_next_page": True}, True),
        ):
            self.http.reset_mock()
            self.http.side_effect = [
                response(
                    data={
                        "status": {**POST, "replies": count},
                        "replies": [REPLY],
                        **extra,
                    }
                )
            ]
            conversation = sources.Conversation(prefer_mirror=True)
            with sources.pool_primary():
                items, cursor = sources.fetch_page(
                    "fxembed", "status", "10", None, conversation=conversation
                )
            self.assertEqual(
                ([item["id"] for item in items], cursor), (["10", "11"], None)
            )
            self.assertEqual(conversation.reported, count)
            self.assertEqual(conversation.pool_supplement, partial)
            self.assertEqual(conversation.endpoint, "fxembed-v2-conversation")
            self.assertFalse(conversation.mirror)
            self.assertTrue(conversation.has_replies)
            self.assertEqual(
                self.http.call_args.args[1],
                POOL + "/2/conversation/10?ranking_mode=likes",
            )
            self.http.assert_called_once()

    def test_pool_status_only_rechecks_for_real_content_or_pagination_gaps(self):
        self.enabled.touch()
        hidden = {"id": "11", "replying_to_status": "10", "type": "tombstone"}
        for primary in (True, False):
            for post, extra, expected in (
                (POST, {}, False),
                (POST, {"replies": [hidden]}, False),
                (POST, {"replies": [], "cursor": {"top": "newer"}}, False),
                (POST, {"cursor": {"bottom": "private-token"}}, True),
                ({**POST, "text": "", "created_timestamp": 1700000000}, {}, True),
                ({**POST, "media": {"photos": [{}]}}, {}, True),
                ({**POST, "truncated": True}, {}, True),
            ):
                with self.subTest(primary=primary, post=post, extra=extra):
                    self.http.reset_mock()
                    self.http.side_effect = [
                        *([] if primary else [response(503), response(503)]),
                        response(data={"status": post, **extra}),
                    ]
                    c = sources.Conversation(ranking="recency")
                    with sources.pool_primary() if primary else nullcontext():
                        items, cursor = sources.fetch_page(
                            "fxembed", "status", "10", None, conversation=c
                        )
                    self.assertEqual([r["id"] for r in items], ["10"])
                    self.assertIsNone(cursor)
                    self.assertEqual(c.pool_supplement, expected)
                    self.assertEqual(self.http.call_count, 1 if primary else 3)
                    if extra.get("replies"):
                        self.assertEqual([r["id"] for r in c.unavailable], ["11"])

    @patch.dict(os.environ, ARCHIVE_POOL_ARTICLES="1")
    def test_primary_conversation_ticket_stays_on_its_own_post_and_ranking(self):
        self.enabled.touch()
        first, second = "p1." + "a" * 48, "p1." + "b" * 48
        nested = {**REPLY, "id": "12", "replying_to": {"status": "11"}}
        for ranking in ("likes", "recency"):
            self.http.reset_mock()
            self.http.side_effect = [
                response(
                    data={
                        "status": POST,
                        "replies": [REPLY],
                        "poolPage": first,
                        "has_next_page": True,
                    }
                ),
                response(
                    data={
                        "status": None,
                        "replies": [REPLY],
                        "poolPage": second,
                        "has_next_page": True,
                    }
                ),
                response(data={"replies": [nested, REPLY], "has_next_page": False}),
            ]
            with sources.pool_primary():
                for before, after, ids in (
                    (None, first, ["10", "11"]),
                    (first, second, []),
                    (second, None, ["12"]),
                ):
                    c = sources.Conversation(
                        ranking, previous={"11"} if before else set()
                    )
                    page = (
                        pool_client.PoolPage("10", ranking, before) if before else None
                    )
                    rows, cursor = sources.fetch_page(
                        "fxembed", "status", "10", page, conversation=c
                    )
                    self.assertEqual([r["id"] for r in rows], ids)
                    self.assertIsNone(cursor)
                    self.assertEqual(c.pool_next, after)
                    self.assertFalse(c.pool_supplement)
                    if after:
                        self.assertNotIn(after, repr(c))
                    if before:
                        self.assertEqual(c.revisited, {"11"})
            url = POOL + "/2/conversation/10?ranking_mode=" + ranking
            self.assertEqual(
                [call.args[1] for call in self.http.call_args_list],
                [url, url + "&pool_page=" + first, url + "&pool_page=" + second],
            )

    def test_conversation_page_rejects_cross_scope_and_raw_tokens_before_dispatch(self):
        self.enabled.touch()
        ticket = "p1." + "x" * 48
        page = pool_client.PoolPage("10", "likes", ticket)
        for cursor in (page, ticket):
            with self.assertRaises(sources.SourceError):
                sources.fetch_page("fxembed", "status", "10", cursor)
        with sources.pool_primary():
            for cursor in (
                ticket,
                pool_client.PoolPage("10", "likes", "bad"),
                pool_client.PoolPage("10", "recency", ticket),
                pool_client.PoolPage("11", "likes", ticket),
                pool_client.PoolPage("10", "replies", ticket),
            ):
                with self.assertRaises(sources.SourceError):
                    sources.fetch_page("fxembed", "status", "10", cursor)
            with self.assertRaises(sources.SourceError):
                sources.fetch_page("fxembed", "timeline", "id:10", page, secondary=True)
        self.http.assert_not_called()

    def test_conversation_continuation_rejects_invalid_or_restricted_responses(self):
        self.enabled.touch()
        ticket = "p1." + "x" * 48
        page = pool_client.PoolPage("10", "likes", ticket)
        for extra in (
            {"poolPage": "guest-cursor"},
            {"poolPage": {"value": ticket}},
            {"status": {**POST, "id": "12"}},
            {"status": {**POST, "author": {**PROFILE, "protected": True}}},
            {"login_required": True},
        ):
            self.http.side_effect = [
                response(data={"status": POST, "replies": [REPLY], **extra})
            ]
            c = sources.Conversation()
            with self.assertRaises(sources.SourceError), sources.pool_primary():
                sources.fetch_page("fxembed", "status", "10", page, conversation=c)
            self.assertIsNone(c.pool_next)

    def test_identical_ticket_and_partial_root_can_only_request_an_independent_recheck(
        self,
    ):
        self.enabled.touch()
        ticket = "p1." + "x" * 48
        for cursor, extra in (
            (pool_client.PoolPage("10", "likes", ticket), {}),
            (None, {"partial": True}),
        ):
            self.http.side_effect = [
                response(
                    data={
                        "status": POST,
                        "replies": [REPLY],
                        "poolPage": ticket,
                        **extra,
                    }
                )
            ]
            c = sources.Conversation()
            with sources.pool_primary():
                _, anonymous = sources.fetch_page(
                    "fxembed", "status", "10", cursor, conversation=c
                )
            self.assertIsNone(anonymous)
            self.assertIsNone(c.pool_next)
            self.assertTrue(c.pool_supplement)

    def test_optional_conversation_and_legacy_gap_never_expose_a_ticket(self):
        self.enabled.touch()
        ticket = "p1." + "x" * 48
        for primary in (True, False):
            self.http.side_effect = [
                *([] if primary else [response(503), response(503)]),
                response(
                    data={
                        "status": POST,
                        "replies": [REPLY],
                        "has_next_page": True,
                        "poolPage": None if primary else ticket,
                    }
                ),
            ]
            c = sources.Conversation("recency")
            with sources.pool_primary() if primary else nullcontext():
                _, cursor = sources.fetch_page(
                    "fxembed", "status", "10", None, conversation=c
                )
            self.assertIsNone(cursor)
            self.assertIsNone(c.pool_next)
            self.assertTrue(c.pool_supplement)

    def test_primary_article_tickets_are_not_shared_with_other_listings(self):
        self.enabled.touch()
        token = "p1." + "z" * 48
        page = pool_client.PoolPage("9", "articles", token)
        for route, uid, cursor in (
            ("media", "9", page), ("statuses", "9", page), ("articles", "99", page),
            ("articles", "9", pool_client.PoolPage("9", "statuses", token)),
            ("articles", "9", "official-cursor"),
        ):
            with self.assertRaises(sources.SourceError), sources.pool_primary():
                sources.fetch_page("fxembed", "timeline", "id:" + uid, cursor, profile=route, secondary=True)
        self.assertIsNone(pool_client.prepare("/2/profile/folio/articles", {}))
        self.assertIsNone(pool_client.prepare("/2/profile/id:9/articles", {"with_replies": "true"}))
        self.http.assert_not_called()
        self.http.side_effect = [response(data={"results": [
            {**POST, "author": {**PROFILE, "protected": True}, "article": {"content": "private"}}
        ]})]
        with self.assertRaises(sources.SourceError), sources.pool_primary():
            sources.fetch_page("fxembed", "timeline", "id:9", None, profile="articles", secondary=True)

    def test_primary_listing_only_returns_and_resumes_its_own_ticket(self):
        self.enabled.touch()
        for route, suffix in (
            ("statuses", "statuses?count=20"),
            ("replies", "statuses?count=20&with_replies=true"),
            ("media", "media?count=20"),
        ):
            self.http.reset_mock()
            ticket = "p1." + "B0_-" * 12
            self.http.side_effect = [
                response(
                    data={
                        "results": [POST],
                        "poolPage": ticket,
                        "cursor": {"bottom": "untrusted-guest-token"},
                    }
                ),
                response(
                    data={
                        "results": [{**POST, "id": "12"}],
                        "poolPage": None,
                        "cursor": {"bottom": ticket},
                    }
                ),
            ]
            with self.subTest(route=route), sources.pool_primary():
                _, next_ticket = sources.fetch_page(
                    "fxembed", "timeline", "id:9", None, profile=route, secondary=True
                )
                self.assertEqual(next_ticket, ticket)
                page = pool_client.PoolPage("9", route, next_ticket)
                self.assertNotIn(ticket, repr(page))
                items, end = sources.fetch_page(
                    "fxembed", "timeline", "id:9", page, profile=route, secondary=True
                )
                self.assertEqual(([item["id"] for item in items], end), (["12"], None))
                first = POOL + "/2/profile/id:9/" + suffix
                self.assertEqual(
                    [c.args[1] for c in self.http.call_args_list],
                    [first, first + "&pool_page=" + ticket],
                )

    def test_pool_ticket_cannot_be_used_outside_its_job_identity_and_route(self):
        self.enabled.touch()
        ticket = "p1." + "a" * 48
        page = pool_client.PoolPage("9", "replies", ticket)
        for route, target, token in (
            ("statuses", "id:9", page),
            ("media", "id:9", page),
            ("replies", "id:7", page),
            ("replies", "id:9", ticket),
            ("replies", "id:9", sources.MirrorPage("other", "guest")),
            ("replies", "id:9", pool_client.PoolPage("9", "replies", "guest")),
        ):
            with self.assertRaises(sources.SourceError), sources.pool_primary():
                sources.fetch_page(
                    "fxembed", "timeline", target, token, profile=route, secondary=True
                )
        for token in (page, ticket):
            for secondary in (False, True):
                with self.assertRaises(sources.SourceError):
                    sources.fetch_page(
                        "fxembed",
                        "timeline",
                        "id:9",
                        token,
                        profile="replies",
                        secondary=secondary,
                    )
            with self.assertRaises(sources.SourceError):
                sources.fetch_page("fxembed", "status", "10", token)
            with self.assertRaises(sources.SourceError), sources.pool_primary():
                sources.fetch_page("fxembed", "status", "10", token)
        self.assertIsNone(
            pool_client.prepare("/2/profile/id:9/statuses", {"pool_page": ticket})
        )
        self.http.assert_not_called()

    def test_only_a_valid_top_level_ticket_can_resume_a_listing(self):
        self.enabled.touch()
        self.assertTrue(pool_client.valid_ticket("p1." + "9" * 6000))
        for value in (
            "p2." + "x" * 50,
            "p1." + "x" * 47,
            "p1." + "x" * 6001,
            "p1." + "x" * 60 + "&scope=wrong",
            {},
            True,
        ):
            self.assertFalse(pool_client.valid_ticket(value))
            self.http.side_effect = [
                response(data={"results": [POST], "poolPage": value})
            ]
            with self.assertRaises(sources.SourceError) as exc, sources.pool_primary():
                sources.fetch_page("fxembed", "timeline", "id:9", None, secondary=True)
            self.assertEqual(exc.exception.code, "invalid_cursor")

    @patch.dict(os.environ, ARCHIVE_POOL_ARTICLES="0")
    def test_primary_rejects_disabled_scope_and_foreign_cursors_before_dispatch(self):
        with self.assertRaises(sources.SourceError) as exc, sources.pool_primary():
            self.profile()
        self.assertEqual(exc.exception.code, "pool_unavailable")
        self.enabled.touch()
        for mode, target, cursor, route in (
            ("timeline", "id:9", "foreign", "replies"),
            ("timeline", "id:9", None, "articles"),
            ("timeline", "folio", None, "media"),
            ("status", "10", "foreign", "replies"),
        ):
            with self.assertRaises(sources.SourceError), sources.pool_primary():
                sources.fetch_page(
                    "fxembed", mode, target, cursor, profile=route, secondary=True
                )
        self.http.assert_not_called()

    def test_primary_propagates_refusals_throttles_and_invalid_or_protected_pages(self):
        self.enabled.touch()
        for status in (401, 403, 429, 503):
            self.http.reset_mock()
            self.http.side_effect = [response(status, {"reason": "protected"})]
            with (
                patch("worker.sources._pause_until", {}),
                self.assertRaises(UpstreamError) as exc,
                sources.pool_primary(),
            ):
                self.profile()
            self.assertEqual(
                (exc.exception.status, exc.exception.provider), (status, "fxembed_pool")
            )
            self.http.assert_called_once()
        for payload in (
            {},
            {"results": [{**POST, "author": {"id": "88"}}]},
            {"results": [{**POST, "author": {**PROFILE, "protected": True}}]},
        ):
            self.http.reset_mock()
            self.http.side_effect = [response(data=payload)]
            with self.assertRaises(sources.SourceError) as exc, sources.pool_primary():
                sources.fetch_page("fxembed", "timeline", "id:9", None, secondary=True)
            self.assertEqual(exc.exception.provider, "fxembed_pool")
            self.http.assert_called_once()
            self.assertTrue(self.http.call_args.args[1].startswith(POOL))

    def test_official_outage_can_supplement_without_converting_a_timeline_checkpoint(
        self,
    ):
        self.enabled.touch()
        with patch.dict(os.environ, {"FXEMBED_SECONDARY_ORIGIN": ""}):
            self.http.side_effect = [
                response(503),
                response(data={"profile": PROFILE}),
                response(500),
            ]
            self.assertEqual(sources.public_profile("folio"), PROFILE)
            self.assertTrue(self.http.call_args.args[1].startswith(POOL))
            with self.assertRaises(UpstreamError):
                sources.fetch_page("fxembed", "timeline", "id:9", None)
            self.assertEqual(self.http.call_count, 3)
            self.http.reset_mock()
            self.http.side_effect = [
                TimeoutError(),
                response(data={"status": POST, "replies": [REPLY]}),
            ]
            conversation = sources.Conversation(ranking="recency")
            items, _ = sources.fetch_page(
                "fxembed", "status", "10", None, conversation=conversation
            )
            self.assertEqual([i["id"] for i in items], ["10", "11"])
            self.assertFalse(conversation.pool_supplement)
            self.assertEqual(self.http.call_count, 2)

    def test_previous_pool_attempt_disables_supplements_for_the_task_only(self):
        self.enabled.touch()
        self.http.side_effect = [
            response(503),
            response(500),
            response(500),
            response(data={"user": PROFILE}),
        ]
        with sources.pool_already_tried():
            with self.assertRaises(UpstreamError):
                self.profile()
            with self.assertRaises(UpstreamError):
                sources.fetch_page("fxembed", "timeline", "id:9", None, secondary=True)
            self.assertEqual(self.http.call_count, 2)
        self.assertEqual(self.profile(), PROFILE)
        self.assertEqual(self.http.call_count, 4)

    def test_track_only_real_first_supplement_even_if_it_fails(self):
        self.enabled.touch()
        for result in (response(data={"user": PROFILE}), response(503)):
            seen = []
            self.http.reset_mock()
            self.http.side_effect = [
                response(500),
                response(500),
                result,
                response(500),
            ]
            with sources.track_pool_attempts(seen.append):
                with (
                    patch.dict(os.environ, {"FXEMBED_POOL_ORIGIN": ""}),
                    self.assertRaises(UpstreamError),
                ):
                    self.profile()
                self.assertEqual(seen, [])
                try:
                    self.profile()
                except UpstreamError as error:
                    self.assertEqual(error.status, 500)
                with self.assertRaises(UpstreamError):
                    sources.fetch_page(
                        "fxembed", "timeline", "id:9", None, secondary=True
                    )
            self.assertEqual(seen, ["/2/profile/folio"])
            self.assertEqual(self.http.call_count, 4)

    def blocked(self, failure=None):
        self.http.reset_mock()
        self.http.side_effect = [
            failure or response(500),
            response(data={"profile": PROFILE}),
        ]
        with self.assertRaises(UpstreamError) as exc:
            self.profile()
        self.assertEqual(exc.exception.provider, "fxembed_mirror")
        self.http.assert_called_once()

    def test_activation_and_pinned_service_origin(self):
        self.blocked()
        self.enabled.touch()
        for origin in (
            "",
            POOL + "/",
            POOL + "@other.example",
            "http://fxtw-pool.kjch.net",
        ):
            with (
                self.subTest(origin=origin),
                patch.dict(os.environ, {"FXEMBED_POOL_ORIGIN": origin}),
            ):
                self.blocked()
        self.enabled.unlink()
        with patch.dict(os.environ, {"FXEMBED_POOL_ORIGIN": POOL}):
            self.http.side_effect = [response(408), response(data={"profile": PROFILE})]
            self.assertEqual(self.profile(), PROFILE)
        call = self.http.call_args
        self.assertEqual(call.args[1].rstrip("?"), POOL + "/2/profile/folio")
        self.assertEqual(call.kwargs["headers"], {"Authorization": "Bearer " + TOKEN})
        self.assertFalse(call.kwargs["redirect"])
        self.assertFalse(call.kwargs["retries"])

    def test_pool_is_not_a_secondary_origin_and_only_accepts_allowlisted_first_pages(
        self,
    ):
        self.enabled.touch()
        with (
            patch.dict(os.environ, {"FXEMBED_SECONDARY_ORIGIN": POOL}),
            self.assertRaises(sources.SourceError),
        ):
            self.profile()
        self.http.assert_not_called()
        self.assertEqual(
            pool_client.prepare("/2/status/10", {})[:2], (POOL + "/2/status/10", {})
        )
        options = {
            "count": 1000,
            "partial": "1",
            "fallback": "fxembed",
            "with_replies": "true",
        }
        query = pool_client.prepare("/2/profile/id:9/statuses", options)[1]
        self.assertEqual(query, {"count": 20, "with_replies": "true"})
        for path in (
            "/status/10",
            "/2/thread/10",
            "/2/profile/folio/media?cursor=token",
            "/2/profile/../escape",
        ):
            self.assertIsNone(pool_client.prepare(path, {}))
        self.assertIsNone(
            pool_client.prepare("/2/status/10", {"cursor": "do-not-forward"})
        )
        self.assertIsNone(
            pool_client.prepare("/2/conversation/10", {"ranking_mode": "other"})
        )

    def test_only_pinned_service_receives_valid_access_headers(self):
        self.enabled.touch()
        self.access.write_text(json.dumps({"id": "test.access", "secret": "fixture"}))
        self.access.chmod(0o600)
        self.http.side_effect = [
            response(500),
            TimeoutError(),
            response(data={"profile": PROFILE}),
        ]
        self.assertEqual(sources.public_profile("folio"), PROFILE)
        calls = self.http.call_args_list
        self.assertEqual([c.kwargs["headers"] for c in calls[:2]], [{}, {}])
        self.assertEqual(
            calls[2].kwargs["headers"],
            {
                "Authorization": "Bearer " + TOKEN,
                "CF-Access-Client-Id": "test.access",
                "CF-Access-Client-Secret": "fixture",
            },
        )

    def test_unsafe_files_and_invalid_access_never_downgrade_authentication(self):
        self.enabled.touch()
        for value in (
            "{}",
            "bad",
            '{"id":"bad","secret":"fixture"}',
            json.dumps({"id": "test.access", "secret": "bad\nheader"}),
        ):
            self.access.write_text(value)
            self.access.chmod(0o600)
            self.blocked()
        self.access.write_text(json.dumps({"id": "test.access", "secret": "fixture"}))
        self.access.chmod(0o640)
        self.blocked()
        self.access.unlink()
        self.access.symlink_to("missing")
        self.blocked()
        self.access.unlink()
        self.token.chmod(0o644)
        self.blocked()
        self.token.chmod(0o600)
        for text in ("A" * 64, "a" * 63, "g" * 64, TOKEN + "\nextra"):
            self.token.write_text(text)
            self.blocked()
        self.token.unlink()
        self.blocked()

    def test_only_mirror_temporary_failures_can_reach_the_pool(self):
        self.enabled.touch()
        for status in (401, 403, 404, 410, 425, 429):
            with self.subTest(status=status), patch("worker.sources._pause_until", {}):
                self.blocked(response(status))
        for data in (
            {"reason": "protected"},
            {"upstream_status": 403},
            {"reason": "login_required"},
            {"upstream_status": 429},
            {"errors": [{"code": 88}]},
            {"profile": {"protected": True}},
            {"error": {"code": 401}},
        ):
            with self.subTest(data=data), patch("worker.sources._pause_until", {}):
                self.blocked(response(500, data))
        with patch("worker.sources._pause_until", {}):
            self.blocked(response(500, headers={"Retry-After": "40"}))
        self.http.reset_mock()
        self.http.side_effect = [response(500)]
        with self.assertRaises(UpstreamError):
            sources.public_profile("folio", official_only=True)
        self.http.assert_called_once()

    def test_pool_errors_and_empty_results_cannot_replace_the_mirror_failure(self):
        self.enabled.touch()
        for failure in (
            response(403),
            response(429),
            response(500),
            TimeoutError(),
            response(200),
            response(data={"profile": {**PROFILE, "protected": True}}),
            response(data={"profile": {**PROFILE, "screen_name": "unrelated"}}),
        ):
            self.http.reset_mock()
            self.http.side_effect = [response(502), failure]
            with (
                patch("worker.sources._pause_until", {}),
                self.assertRaises(UpstreamError) as exc,
            ):
                self.profile()
            self.assertEqual(
                (exc.exception.provider, exc.exception.status), ("fxembed_mirror", 502)
            )
            self.assertEqual(self.http.call_count, 2)

    def test_unrelated_and_protected_timeline_rows_are_never_imported(self):
        self.enabled.touch()
        for row in (
            {**POST, "recommended": True},
            {**POST, "author": {"id": "88"}},
            {**POST, "quote": {**POST, "author": {**PROFILE, "protected": True}}},
        ):
            self.http.side_effect = [response(503), response(data={"results": [row]})]
            with self.assertRaises(UpstreamError) as failure:
                sources.fetch_page(
                    "fxembed", "timeline", "id:9", None, profile="media", secondary=True
                )
            self.assertEqual(failure.exception.status, 503)

    def test_refusal_after_earlier_mirror_outage_cancels_the_candidate(self):
        self.enabled.touch()
        for failure in (
            response(401),
            response(403),
            response(429),
            response(500, headers={"Retry-After": "18"}),
        ):
            self.http.reset_mock()
            self.http.side_effect = [response(500), failure]
            with (
                patch("worker.sources._pause_until", {}),
                self.assertRaises(UpstreamError),
            ):
                sources.fetch_page(
                    "fxembed",
                    "status",
                    "10",
                    None,
                    conversation=sources.Conversation(prefer_mirror=True),
                )
            self.assertEqual(self.http.call_count, 2)

    def test_mirror_timeline_supplement_cannot_replay_or_export_a_cursor(self):
        self.enabled.touch()
        self.http.side_effect = [
            response(data={"code": 503}),
            response(
                data={
                    "results": [POST],
                    "cursor": {"bottom": "foreign"},
                    "poolPage": "p1." + "a" * 48,
                }
            ),
            response(503),
        ]
        items, cursor = sources.fetch_page(
            "fxembed", "timeline", "id:9", None, profile="statuses", secondary=True
        )
        self.assertEqual(([item["id"] for item in items], cursor), (["10"], None))
        self.assertEqual(
            self.http.call_args.args[1], POOL + "/2/profile/id:9/statuses?count=20"
        )
        token = sources.MirrorPage(digest([MIRROR, "id:9", "statuses"]), "mirror-only")
        with self.assertRaises(UpstreamError):
            sources.fetch_page(
                "fxembed", "timeline", "id:9", token, profile="statuses", secondary=True
            )
        self.assertEqual(self.http.call_count, 3)
        self.assertTrue(self.http.call_args.args[1].startswith(MIRROR))

    def test_missing_comments_do_not_start_a_mirror_or_pool_request(self):
        self.enabled.touch()
        self.http.side_effect = [response(data={"status": POST})]
        conversation = sources.Conversation()
        items, cursor = sources.fetch_page(
            "fxembed", "status", "10", None, conversation=conversation
        )
        self.assertEqual(([i["id"] for i in items], cursor), (["10"], None))
        self.assertEqual(items[0]["text"], "example")
        self.assertEqual(conversation.reported, 2)
        self.assertFalse(conversation.pool_supplement or conversation.mirror)
        self.http.assert_called_once()

    def test_official_post_after_mirror_failure_needs_no_pool_comment_probe(self):
        self.enabled.touch()
        self.http.side_effect = [response(502), response(data={"status": POST})]
        conversation = sources.Conversation(prefer_mirror=True)
        items, cursor = sources.fetch_page(
            "fxembed", "status", "10", None, conversation=conversation
        )
        self.assertEqual(([i["id"] for i in items], cursor), (["10"], None))
        self.assertFalse(conversation.pool_supplement or conversation.mirror)
        self.assertTrue(self.http.call_args.args[1].startswith(sources.OFFICIAL))
        self.assertEqual(self.http.call_count, 2)

    def test_missing_public_comment_rechecks_pool_once_only_on_explicit_review(self):
        self.enabled.touch()
        for manual, reply in ((False, {}), (True, {"reason": "protected"}), (True, {})):
            with (
                self.subTest(manual=manual, reply=reply),
                patch.dict(os.environ, FXEMBED_SECONDARY_ORIGIN=""),
            ):
                self.http.reset_mock()
                self.http.side_effect = lambda method, url, reply=reply, **kw: (
                    response(data={"status": POST, "replies": []})
                    if url.startswith(POOL)
                    else response(404, reply)
                )
                conversation = sources.Conversation()
                conversation.verify_missing = manual
                if manual and not reply:
                    rows, _ = sources.fetch_page(
                        "fxembed", "status", "10", None, conversation=conversation
                    )
                    self.assertEqual([r["id"] for r in rows], ["10"])
                else:
                    with self.assertRaises((UpstreamError, sources.SourceError)):
                        sources.fetch_page("fxembed", "status", "10", None, conversation=conversation)
                self.assertEqual(
                    sum(c.args[1].startswith(POOL) for c in self.http.call_args_list),
                    int(manual and not reply),
                )
                self.assertLessEqual(self.http.call_count, 6)

    def test_mirror_and_official_misses_do_not_expand_post_budget_repeatedly(self):
        self.enabled.touch()
        self.http.side_effect = lambda method, url, **kw: (
            response(data={"status": POST, "replies": []})
            if url.startswith(POOL)
            else response(500)
        )
        conversation = sources.Conversation(prefer_mirror=True)
        items, cursor = sources.fetch_page(
            "fxembed", "status", "10", None, conversation=conversation
        )
        self.assertEqual(([i["id"] for i in items], cursor), (["10"], None))
        self.assertEqual(
            sum(c.args[1].startswith(POOL) for c in self.http.call_args_list), 1
        )
        self.assertLessEqual(self.http.call_count, 7)
        self.assertFalse(conversation.pool_supplement)
        self.http.reset_mock()
        with self.assertRaises(UpstreamError):
            sources.fetch_page(
                "fxembed",
                "status",
                "10",
                "mirror-token",
                conversation=sources.Conversation(mirror=True),
            )
        self.http.assert_called_once()
        self.assertTrue(self.http.call_args.args[1].startswith(MIRROR))

    def test_pool_cooldown_is_durable_and_never_throttles_anonymous_hosts(self):
        self.enabled.touch()
        db = self.enterContext(connect())
        self.enterContext(
            patch("worker.provider_limit.connect", return_value=nullcontext(db))
        )
        self.enterContext(provider_limit.monitor())
        self.http.side_effect = [
            response(500),
            response(429, headers={"Retry-After": "120"}),
            response(500),
            response(data={"profile": PROFILE}),
        ]
        try:
            for _ in range(2):
                with self.assertRaises(UpstreamError) as exc:
                    self.profile()
                self.assertEqual(exc.exception.status, 500)
            rows = db.execute(
                """SELECT provider FROM provider_cooldowns WHERE retry_at > now()+interval '110 seconds'"""
            ).fetchall()
            self.assertEqual(rows, [{"provider": "fxembed_pool"}])
            self.assertEqual(
                sources.public_profile("folio", official_only=True), PROFILE
            )
            self.assertEqual(self.http.call_count, 4)
        finally:
            db.rollback()
