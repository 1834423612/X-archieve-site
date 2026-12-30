"""Offline public coverage checks. All providers and credentials are synthetic."""

from unittest import TestCase
from unittest.mock import patch

from worker import jobs, pool_client, sources
from worker.database import connect
from worker.ingest import ingest_page, queue
from worker.media import UpstreamError


def post(pid, uid="9", **fields):
    return {
        "id": pid,
        "author": {"id": uid, "screen_name": "sample"},
        "text": pid,
        **fields,
    }


class CoverageReview(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.enterContext(
            patch.dict(
                "os.environ",
                FXEMBED_SECONDARY_ORIGIN="",
                FXEMBED_POOL_ORIGIN=pool_client.ORIGIN,
            )
        )
        self.enterContext(
            patch(
                "worker.pool_client._headers",
                return_value={"Authorization": "simulated"},
            )
        )
        self.transport = self.enterContext(patch("worker.sources.request_json"))

    def timeline(self, **fields):
        self.db.execute(
            "INSERT INTO targets(handle,user_id,source,state) VALUES ('sample','9','fxembed','syncing')"
        )
        queue(
            self.db,
            "timeline",
            "review",
            {
                "source": "fxembed",
                "handle": "sample",
                "anchorUserId": "9",
                "scope": "review",
                "coverageCheck": "media_only",
                **fields,
            },
        )
        return jobs.claim(self.db, lane="source")

    def process(self, job):
        with jobs.pool_scope(job, self.db):
            jobs.process(self.db, job)
        return self.db.execute(
            "SELECT payload FROM jobs WHERE dedupe_key='review'"
        ).fetchone()["payload"]

    def test_one_pool_head_before_degrading_preserves_official_cursor_and_local_data(
        self,
    ):
        ingest_page(
            self.db, {"posts": [{"id": "11", "author": {"id": "9"}, "text": "saved"}]}
        )
        self.db.execute("INSERT INTO exclusions(post_id) VALUES('12')")
        job = self.timeline()
        self.db.execute(
            """UPDATE targets SET capture_policy='{"reply":false,"comments":false}'"""
        )
        alternate = [
            post("10", replies=5),
            post("11"),
            post("12"),
            post("13", "8"),
            post("14", replying_to={"status": "12"}),
            post("15"),
        ]
        self.transport.side_effect = [
            UpstreamError(404),
            {
                "results": alternate,
                "poolPage": "p1." + "t" * 51,
                "cursor": {"bottom": "foreign"},
            },
            {"results": [post("15")], "cursor": {"bottom": "own"}},
        ]
        payload = self.process(job)
        calls = self.transport.call_args_list
        self.assertEqual(len(calls), 3)
        self.assertEqual(
            calls[1].args[:2],
            (
                pool_client.ORIGIN + "/2/profile/id:9/statuses",
                {"count": 20, "with_replies": "true"},
            ),
        )
        self.assertEqual(payload["coverageReview"]["added"], 1)
        self.assertTrue(payload["pool"]["listing"])
        self.assertEqual(
            self.db.execute(
                "SELECT cursor FROM source_progress WHERE scope='review:fxembed'"
            ).fetchone()["cursor"],
            "own",
        )
        self.assertEqual(
            [
                r["post_id"]
                for r in self.db.execute(
                    "SELECT post_id FROM posts WHERE NOT is_stub ORDER BY post_id"
                )
            ],
            ["10", "11", "15"],
        )
        self.assertEqual(
            self.db.execute(
                "SELECT full_text FROM post_versions WHERE post_id='11'"
            ).fetchone()["full_text"],
            "saved",
        )
        self.assertIsNone(self.db.execute("SELECT FROM reply_candidates").fetchone())

    def test_previous_pool_listing_counts_once_without_another_pool_read(self):
        job = self.timeline(
            pool={
                "uid": "9",
                "route": "replies",
                "listing": True,
                "pages": 1,
                "added": 2,
            }
        )
        self.transport.side_effect = [
            UpstreamError(500),
            UpstreamError(500),
            {"results": [post("11")]},
        ]
        payload = self.process(job)
        self.assertEqual(payload["coverageReview"]["source"], "pool")
        self.assertTrue(
            all(
                c.args[0].startswith(sources.OFFICIAL)
                for c in self.transport.call_args_list
            )
        )

    def test_both_misses_record_a_bounded_check_without_claiming_full_history(self):
        self.transport.side_effect = [
            UpstreamError(404),
            UpstreamError(404),
            UpstreamError(404),
            {"results": [post("10")]},
        ]
        payload = self.process(self.timeline())
        self.assertEqual(payload["coverageReview"]["outcome"], "inconclusive")
        self.assertEqual(
            self.db.execute(
                "SELECT state FROM source_progress WHERE scope='review:fxembed'"
            ).fetchone()["state"],
            "media_only",
        )
        self.assertEqual(
            sum(
                c.args[0].startswith(pool_client.ORIGIN)
                for c in self.transport.call_args_list
            ),
            1,
        )

    def test_first_public_comment_miss_uses_second_reader_before_same_origin_status(
        self,
    ):
        self.transport.side_effect = [
            UpstreamError(404),
            {
                "status": post("20"),
                "replies": [post("21", replying_to={"status": "20"})],
            },
        ]
        items, cursor = sources.fetch_page(
            "fxembed",
            "status",
            "20",
            None,
            conversation=sources.Conversation(verify_missing=True),
        )
        self.assertEqual(([x["id"] for x in items], cursor), (["20", "21"], None))
        self.assertEqual(
            self.transport.call_args.args[0], pool_client.ORIGIN + "/2/conversation/20"
        )

    def test_explicit_limits_and_denials_are_not_reviewed(self):
        job = self.timeline()
        for exc in (
            UpstreamError(429),
            UpstreamError(503, 30),
            sources.SourceError("private", "profile_protected"),
        ):
            with self.subTest(exc=exc):
                self.transport.reset_mock()
                self.transport.side_effect = exc
                with self.assertRaises(type(exc)):
                    self.process(job)
                self.transport.assert_called_once()

    def test_no_optional_read_on_pinned_list(self):
        job = self.timeline(profileRoute="replies")
        self.transport.side_effect = UpstreamError(404)
        with self.assertRaises(UpstreamError):
            self.process(job)
        self.transport.assert_called_once()

    def test_disabled_or_cooling_pool_does_not_consume_the_check(self):
        job = self.timeline()
        self.db.execute(
            "INSERT INTO provider_cooldowns VALUES ('fxembed_pool',now()+interval '10 minutes')"
        )
        self.transport.side_effect = [UpstreamError(404), {"results": [post("11")]}]
        self.assertNotIn("coverageReview", self.process(job))
        self.assertTrue(
            all(
                c.args[0].startswith(sources.OFFICIAL)
                for c in self.transport.call_args_list
            )
        )

    def test_two_missing_conversations_stop_and_a_limit_or_timeout_never_confirms_a_miss(
        self,
    ):
        for alternate, expected in (
            (UpstreamError(404), 404),
            (UpstreamError(429), 429),
            (UpstreamError(503, 17), 503),
            (TimeoutError(), None),
        ):
            with self.subTest(alternate=alternate):
                self.transport.reset_mock()
                self.transport.side_effect = [UpstreamError(404), alternate]
                with self.assertRaises(type(alternate)) as error:
                    sources.fetch_page(
                        "fxembed",
                        "status",
                        "20",
                        None,
                        conversation=sources.Conversation(verify_missing=True),
                    )
                self.assertEqual(getattr(error.exception, "status", None), expected)
                self.assertEqual(self.transport.call_count, 2)

    def test_two_anonymous_misses_need_no_third_provider(self):
        with patch.dict(
            "os.environ", FXEMBED_SECONDARY_ORIGIN="https://mirror.example.org"
        ):
            self.transport.side_effect = UpstreamError(404)
            with self.assertRaises(UpstreamError):
                sources.fetch_page(
                    "fxembed",
                    "status",
                    "20",
                    None,
                    conversation=sources.Conversation(verify_missing=True),
                )
            self.assertEqual(self.transport.call_count, 2)

    def test_missing_conversation_pool_first_then_official_does_not_restart_same_host_routes(
        self,
    ):
        from worker import reply_queue

        self.transport.return_value = {"results": [post("10", replies=3)]}
        self.process(self.timeline(recent=True))
        reply_queue.dispatch(self.db)
        self.transport.reset_mock()
        self.transport.side_effect = UpstreamError(404)
        first = jobs.claim(self.db, lane="pool")
        self.assertTrue(first["payload"]["replyQueue"])
        first["_poolLease"] = True
        with self.assertRaises(UpstreamError) as error, jobs.pool_scope(first, self.db):
            jobs.process(self.db, first)
        jobs.handle_failure(self.db, first, error.exception)
        second = jobs.claim(self.db, lane="source")
        self.assertEqual(first["job_id"], second["job_id"])
        with (
            self.assertRaises(UpstreamError) as error,
            jobs.pool_scope(second, self.db),
        ):
            jobs.process(self.db, second)
        jobs.handle_failure(self.db, second, error.exception)
        closed = self.db.execute(
            "SELECT * FROM jobs WHERE job_id=%s", (second["job_id"],)
        ).fetchone()
        self.assertEqual(closed["payload"]["retiredReason"], "remote_post")
        self.assertEqual(closed["state"], "succeeded")
        self.assertEqual(
            self.db.execute(
                "SELECT reason FROM remote_posts WHERE post_id='10'"
            ).fetchone()["reason"],
            "unavailable",
        )
        self.assertEqual(
            [c.args[0] for c in self.transport.call_args_list],
            [
                pool_client.ORIGIN + "/2/conversation/10",
                sources.OFFICIAL + "/2/conversation/10",
            ],
        )

    def test_official_then_pool_404_settle_same_job_in_two_requests(self):
        from worker import reply_queue

        self.transport.return_value = {"results": [post("10", replies=3)]}
        self.process(self.timeline(recent=True))
        reply_queue.dispatch(self.db)
        self.transport.reset_mock()
        self.transport.side_effect = UpstreamError(404)
        job = jobs.claim(self.db, lane="source")
        with self.assertRaises(UpstreamError) as error, jobs.pool_scope(job, self.db):
            jobs.process(self.db, job)
        jobs.handle_failure(self.db, job, error.exception)
        self.assertEqual(self.transport.call_count, 2)
        self.assertEqual(self.db.execute("SELECT state FROM jobs WHERE job_type='status'").fetchone()["state"], "succeeded")

    def test_positive_count_empty_pool_head_gets_one_public_retry(self):
        from worker import reply_queue

        self.transport.return_value = {"results": [post("10", replies=3)]}
        self.process(self.timeline(recent=True))
        reply_queue.dispatch(self.db)
        self.transport.reset_mock()
        self.transport.return_value = {"status": post("10", replies=3), "replies": []}
        first = jobs.claim(self.db, lane="pool")
        first["_poolLease"] = True
        with jobs.pool_scope(first, self.db):
            jobs.process(self.db, first)
        self.db.execute("UPDATE jobs SET run_after=now() WHERE job_type='status'")
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        second = jobs.claim(self.db, lane="source")
        self.assertIsNotNone(second)
        with jobs.pool_scope(second, self.db):
            jobs.process(self.db, second)
        self.assertEqual(self.transport.call_count, 2)
        self.assertEqual(self.db.execute("SELECT state FROM jobs WHERE job_type='status'").fetchone()["state"], "succeeded")

    def test_protected_target_cannot_be_reviewed(self):
        job = self.timeline()
        self.db.execute(
            "INSERT INTO protected_authors(user_id,handle) VALUES ('9','sample')"
        )
        self.transport.side_effect = [UpstreamError(404), {"results": [post("11")]}]
        self.assertNotIn("coverageReview", self.process(job))
        self.assertTrue(
            all(
                c.args[0].startswith(sources.OFFICIAL)
                for c in self.transport.call_args_list
            )
        )

    def test_earlier_public_check_disables_repeat_on_a_new_job_for_the_same_owner(self):
        job = self.timeline()
        queue(
            self.db,
            "timeline",
            "recent",
            {"source": "fxembed", "handle": "sample", "anchorUserId": "9"},
        )
        self.db.execute("""INSERT INTO queue_job_sources(job_id,source,requests,failed,limited,saved_pages,
                                     added,last_at,last_route,last_status,last_ok)
                          SELECT job_id,'pool',1,1,0,0,0,now(),'replies',404,false
                            FROM jobs WHERE dedupe_key='recent'""")
        self.transport.side_effect = [UpstreamError(404), {"results": [post("11")]}]
        self.assertNotIn("coverageReview", self.process(job))
        self.assertTrue(
            all(
                c.args[0].startswith(sources.OFFICIAL)
                for c in self.transport.call_args_list
            )
        )

    def test_a_cooling_unpinned_head_keeps_the_other_readers_verified_posts(self):
        from worker import route_health

        for all_cold in (True, False):
            with self.subTest(all_cold=all_cold), self.db.transaction(force_rollback=True):
                job = self.timeline()
                real_fetch = sources.fetch_page
                self.transport.reset_mock()
                self.transport.side_effect = [
                    {"results": [post("99")], "poolPage": "p1." + "a" * 64},
                    {"results": [post("8")], "cursor": {"bottom": "own"}},
                ]

                def cooled(*args, all_cold=all_cold, real_fetch=real_fetch, **options):
                    if not options.get("secondary") and (all_cold or options["profile"] == "replies"):
                        raise route_health.Cooling(self.db.execute("SELECT now() t").fetchone()["t"])
                    return real_fetch(*args, **options)

                with patch.object(sources, "fetch_page", side_effect=cooled):
                    payload = self.process(job)
                self.assertEqual(payload["coverageReview"]["added"], 1)
                self.assertEqual(self.transport.call_count, 1 if all_cold else 2)
                self.assertTrue(self.transport.call_args_list[0].args[0].startswith(pool_client.ORIGIN))
                self.assertIsNotNone(self.db.execute("SELECT FROM posts WHERE post_id='99'").fetchone())
                progress = self.db.execute("SELECT state,cursor FROM source_progress WHERE scope='review:fxembed'").fetchone()
                if all_cold:
                    self.assertEqual(progress, {"state": "posts_only", "cursor": None})
                else:
                    self.assertEqual(progress["cursor"], "own")

    def test_usable_pool_head_is_saved_even_when_the_official_timeline_is_down(self):
        self.transport.side_effect = [
            UpstreamError(500),
            {"results": [post("11")], "poolPage": "p1." + "z" * 53},
            UpstreamError(500),
            UpstreamError(500),
        ]
        payload = self.process(self.timeline())
        self.assertEqual(payload["coverageReview"]["added"], 1)
        self.assertIsNotNone(
            self.db.execute("SELECT FROM posts WHERE post_id='11'").fetchone()
        )
        self.assertEqual(
            self.db.execute(
                "SELECT state,cursor FROM source_progress WHERE scope='review:fxembed'"
            ).fetchone(),
            {"state": "posts_only", "cursor": None},
        )
        self.assertEqual(
            self.db.execute(
                "SELECT state FROM jobs WHERE dedupe_key='review'"
            ).fetchone()["state"],
            "succeeded",
        )
