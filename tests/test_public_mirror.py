import threading
from concurrent.futures import ThreadPoolExecutor
from unittest import TestCase
from unittest.mock import patch

from worker import jobs, sources
from worker.crawl import dashboard, enqueue, pause_job
from worker.database import connect
from worker.ingest import queue
from worker.media import UpstreamError
from worker.reader import feed

PRIMARY = "https://api.fxtwitter.com"
MIRROR = "https://mirror.example.org"


def row(pid, uid="9"):
    return {"id": pid, "author": {"id": uid, "screen_name": "folio"}, "text": "public"}


class MirrorTests(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.enterContext(
            patch.dict(
                "os.environ",
                {
                    "FXEMBED_SECONDARY_ORIGIN": MIRROR,
                    "FXEMBED_PROFILE_ORIGIN": "",
                    "ARCHIVE_PAGE_INTERVAL": "6",
                },
            )
        )
        self.original = sources.request_json
        self.transport = self.enterContext(patch("worker.sources.request_json"))

    def take(self):
        job = jobs.claim(self.db, lane="mirror")
        self.assertIsNotNone(job)
        return job

    def test_two_accounts_can_start_together_but_only_a_single_lease_per_account(self):
        enqueue(self.db, [("handle", "folio"), ("handle", "another"), ("handle", "later")])
        jobs.schedule(self.db)
        first = jobs.claim(self.db, lane="source")
        self.assertIsNotNone(first)
        queue(self.db, "timeline", "sweep", {**first["payload"], "backlog": True}, priority=1)
        second = self.take()
        self.assertNotEqual(first["payload"]["handle"], second["payload"]["handle"])
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.assertIsNone(jobs.claim(self.db, lane="mirror"))
        self.assertIn("mirror", jobs.queue_lanes())

    def test_mirror_profile_handoff_is_not_an_attempt_or_new_job(self):
        enqueue(self.db, [("handle", "folio")])
        jobs.schedule(self.db)
        job = self.take()
        self.transport.return_value = {"user": {"id": "9", "screen_name": "folio"}}
        jobs.process_mirror(self.db, job)
        self.transport.assert_called_once_with(MIRROR + "/2/profile/folio", {}, {})
        self.assertEqual(self.db.execute("select user_id from targets").fetchone()["user_id"], "9")
        self.assertIsNone(jobs.claim(self.db, lane="mirror"))
        task = jobs.claim(self.db, lane="source")
        self.assertEqual((task["job_id"], task["attempts"]), (job["job_id"], 1))
        self.transport.return_value = {"results": [row("101")]}
        jobs.process(self.db, task)
        self.assertEqual(self.transport.call_args.args[0], PRIMARY + "/2/profile/id:9/statuses")
        self.assertEqual(feed(self.db, {})["total"], 1)
        self.assertTrue(dashboard(self.db, {})["dualSource"])

    def test_anonymous_mirror_can_only_supply_a_hint_until_exact_public_identity(self):
        enqueue(self.db, [("handle", "folio")])
        jobs.schedule(self.db)
        self.transport.side_effect = [
            {"code": 404, "reason": "suspended", "id": "9"},
            UpstreamError(404),
            {"user": {"id": "9", "screen_name": "folio", "protected": False}},
            {"results": [row("7")]},
        ]
        jobs.process_mirror(self.db, self.take())
        self.assertIsNone(self.db.execute("select user_id from targets").fetchone()["user_id"])
        self.assertIsNone(self.db.execute("select 1 from remote_accounts").fetchone())
        self.assertEqual(self.transport.call_count, 1)
        jobs.process(self.db, jobs.claim(self.db, lane="source"))
        self.assertEqual(self.transport.call_args_list[2].args[0], PRIMARY + "/2/profile/id:9")
        self.assertEqual(feed(self.db, {})["total"], 1)

    def test_intermittent_missing_uid_is_rechecked_in_a_later_public_attempt(self):
        enqueue(self.db, [("handle", "folio")])
        jobs.schedule(self.db)
        self.transport.side_effect = [
            {"code": 404, "reason": "suspended"},
            UpstreamError(404),
            UpstreamError(404),
            {"code": 404, "reason": "suspended", "id": "9"},
            {"user": {"id": "9", "screen_name": "folio", "protected": False}},
            {"results": [row("7")]},
        ]
        jobs.process_mirror(self.db, self.take())
        first = jobs.claim(self.db, lane="source")
        with self.assertRaises(sources.SourceError) as report:
            jobs.process(self.db, first)
        jobs.handle_failure(self.db, first, report.exception)
        self.assertEqual(self.transport.call_count, 2)
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.db.execute("update jobs set run_after=now() where job_type='timeline'")
        jobs.process(self.db, jobs.claim(self.db, lane="source"))
        self.assertEqual(feed(self.db, {})["total"], 1)
        self.assertIsNone(self.db.execute("select 1 from remote_accounts").fetchone())

    def test_self_500_returns_to_primary_without_recording_an_unavailable_post(self):
        enqueue(self.db, [("handle", "folio")])
        jobs.schedule(self.db)
        self.transport.side_effect = [
            UpstreamError(500),
            {"user": {"id": "9", "screen_name": "folio"}},
            {"results": [row("7")]},
        ]
        jobs.process_mirror(self.db, self.take())
        jobs.process(self.db, jobs.claim(self.db, lane="source"))
        self.assertEqual(
            [c.args[0].split("/2/")[0] for c in self.transport.call_args_list],
            [MIRROR, PRIMARY, PRIMARY],
        )
        self.assertEqual(feed(self.db, {})["total"], 1)
        self.assertEqual(dashboard(self.db, {})["jobs"][0]["mirror"]["state"], "unavailable")

    def stalled(self):
        self.db.execute(
            "INSERT INTO targets(handle,source,state,user_id) VALUES('folio','fxembed','syncing','9')"
        )
        queue(
            self.db,
            "timeline",
            "abc",
            {
                "source": "fxembed",
                "handle": "folio",
                "scope": "abc",
                "anchorUserId": "9",
                "profileRoute": "statuses",
            },
        )
        self.db.execute("UPDATE jobs SET last_error_code='http_500',attempts=3")
        self.db.execute(
            "INSERT INTO source_progress(scope,cursor,state,pages) VALUES('abc:fxembed','private-cursor','in_progress',4)"
        )

    def test_mirror_uses_first_page_only_partial_statuses_without_forwarding_to_official(self):
        self.transport.return_value = {
            "code": 200, "partial": True, "source_code": 500, "source_route": "replies",
            "results": [row("111")], "cursor": {"bottom": "foreign"},
        }
        posts, cursor = sources.fetch_page(
            "fxembed", "timeline", "id:9", None, profile="statuses", secondary=True
        )
        self.assertEqual(self.transport.call_args.args[1]["partial"], "1")
        self.assertNotIn("fallback", self.transport.call_args.args[1])
        self.assertEqual([post["id"] for post in posts], ["111"])
        self.assertIsNone(cursor)
        with self.assertRaises(sources.SourceError):
            sources.fetch_page("fxembed", "timeline", "id:9", "old", profile="statuses", secondary=True)
        self.assertEqual(self.transport.call_count, 1)

    def test_partial_media_is_only_for_mirror_and_never_provides_a_cursor(self):
        self.transport.return_value = {
            "code": 200, "partial": True, "source_code": 500,
            "results": [row("111")], "cursor": {"bottom": "incompatible"},
        }
        posts, cursor = sources.fetch_page(
            "fxembed", "timeline", "id:9", None, profile="media", secondary=True
        )
        self.assertEqual(self.transport.call_args.args[1]["partial"], "1")
        self.assertEqual([post["id"] for post in posts], ["111"])
        self.assertIsNone(cursor)
        with self.assertRaises(sources.SourceError):
            sources.fetch_page("fxembed", "timeline", "id:9", "original", profile="media")
        self.assertNotIn("partial", self.transport.call_args.args[1])

    def test_mirror_supplements_public_posts_without_stealing_or_discarding_the_cursor(self):
        self.stalled()
        self.transport.return_value = {
            "results": [row("111"), row("222", "11"), {**row("3"), "recommended": True}],
            "cursor": {"bottom": "other"},
        }
        jobs.process_mirror(self.db, self.take())
        self.assertNotIn("private-cursor", str(self.transport.call_args))
        self.assertEqual(self.transport.call_args.args[0], MIRROR + "/2/profile/id:9/statuses")
        self.assertEqual([p["id"] for p in feed(self.db, {})["posts"]], ["111"])
        self.assertEqual(
            self.db.execute("select pages,cursor from source_progress").fetchone(),
            {"pages": 4, "cursor": "private-cursor"},
        )
        self.assertEqual(
            self.db.execute(
                "select attempts,last_error_code from jobs where dedupe_key='abc'"
            ).fetchone(),
            {"attempts": 3, "last_error_code": "http_500"},
        )
        self.assertEqual(
            dashboard(self.db, {})["jobs"][0]["mirror"], {"state": "supplement", "added": 1}
        )
        self.assertIsNone(jobs.claim(self.db, lane="mirror"))

    def test_manual_pause_while_mirror_is_reading_wins(self):
        self.stalled()
        job = self.take()

        def pause(*args):
            pause_job(self.db, job["job_id"])
            return {"results": [row("111")]}

        self.transport.side_effect = pause
        with self.assertRaises(jobs.LostLease):
            jobs.process_mirror(self.db, job)
        self.assertEqual(feed(self.db, {})["total"], 0)

    def cool_primary(self):
        self.db.execute("""INSERT INTO timeline_health(source,route,pagination,level,retry_at)
                         VALUES ('official','statuses',true,1,now()+interval '60 seconds')""")

    def test_mirror_can_advance_its_own_cursor_only_while_primary_is_cooling(self):
        self.stalled()
        self.transport.return_value = {"results": [row("101")], "cursor": {"bottom": "guest-1"}}
        jobs.process_mirror(self.db, self.take())
        self.assertIsNone(jobs.claim(self.db, lane="mirror"))
        self.cool_primary()
        for page in (2, 3):
            self.transport.return_value = {
                "results": [row(str(100 + page)), row("99", "88"), {**row("8"), "recommended": True}],
                "cursor": {"bottom": f"guest-{page}"},
            }
            jobs.process_mirror(self.db, self.take())
            self.transport.assert_called_with(
                MIRROR + "/2/profile/id:9/statuses", {"count": 20, "cursor": f"guest-{page - 1}"}, {}
            )
        self.assertIsNone(jobs.claim(self.db, lane="mirror"))
        self.assertEqual(feed(self.db, {})["total"], 3)
        progress = self.db.execute("SELECT pages,cursor FROM source_progress").fetchone()
        self.assertEqual(progress, {"pages": 4, "cursor": "private-cursor"})
        self.assertEqual(
            self.db.execute("SELECT attempts FROM jobs WHERE dedupe_key='abc'").fetchone()["attempts"], 3
        )
        record = dashboard(self.db, {})["jobs"][0]
        self.assertEqual(record["mirror"]["added"], 3)
        self.assertNotIn("guest-", str(record))

    def test_mirror_never_continues_a_downgraded_response(self):
        self.stalled()
        self.cool_primary()
        self.transport.return_value = {
            "results": [row("111")],
            "partial": True,
            "cursor": {"bottom": "untrusted"},
        }
        jobs.process_mirror(self.db, self.take())
        self.assertIsNone(jobs.claim(self.db, lane="mirror"))

    def test_mirror_discards_repeated_page_even_with_different_token(self):
        self.stalled()
        self.cool_primary()
        for token in ("a", "b"):
            self.transport.return_value = {"results": [row("111")], "cursor": {"bottom": token}}
            jobs.process_mirror(self.db, self.take())
        self.assertIsNone(jobs.claim(self.db, lane="mirror"))
        self.assertEqual(feed(self.db, {})["total"], 1)

    def test_mirror_continuation_rechecks_host_and_honors_global_pause(self):
        self.stalled()
        self.cool_primary()
        self.transport.return_value = {"results": [row("111")], "cursor": {"bottom": "guest-a"}}
        jobs.process_mirror(self.db, self.take())
        self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed',now()+interval '5 minutes')")
        self.assertIsNone(jobs.claim(self.db, lane="mirror"))
        self.db.execute("DELETE FROM provider_cooldowns")
        with patch.dict("os.environ", {"FXEMBED_SECONDARY_ORIGIN": "https://other.example.org"}):
            jobs.process_mirror(self.db, self.take())
        self.transport.assert_called_once()
        self.assertIsNone(jobs.claim(self.db, lane="mirror"))

    def test_mirror_denial_stops_without_discarding_already_saved_results(self):
        self.stalled()
        self.cool_primary()
        self.transport.side_effect = [
            {"results": [row("111")], "cursor": {"bottom": "guest-a"}},
            UpstreamError(403),
        ]
        jobs.process_mirror(self.db, self.take())
        jobs.process_mirror(self.db, self.take())
        self.assertIsNone(jobs.claim(self.db, lane="mirror"))
        self.assertEqual(dashboard(self.db, {})["jobs"][0]["mirror"]["added"], 1)
        self.assertEqual(self.transport.call_count, 2)

    def test_supplement_stops_if_author_becomes_protected(self):
        self.stalled()
        self.cool_primary()
        self.transport.return_value = {"results": [row("111")], "cursor": {"bottom": "guest-a"}}
        jobs.process_mirror(self.db, self.take())
        self.db.execute("INSERT INTO protected_authors(user_id,handle) VALUES('9','folio')")
        self.assertIsNone(jobs.claim(self.db, lane="mirror"))

    def test_supplement_cannot_cross_uid_list_or_primary_origin(self):
        cursor = sources.MirrorPage(sources.digest([MIRROR, "id:9", "statuses"]), "opaque")
        for uid, kind, secondary in (
            ("12", "statuses", True),
            ("9", "media", True),
            ("9", "statuses", False),
        ):
            with self.assertRaises(sources.SourceError):
                sources.fetch_page(
                    "fxembed", "timeline", "id:" + uid, cursor, profile=kind, secondary=secondary
                )
        self.transport.assert_not_called()

    def test_rate_limit_applies_to_both(self):
        self.stalled()
        self.transport.side_effect = UpstreamError(429, 700)
        jobs.process_mirror(self.db, self.take())
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.assertIsNone(jobs.claim(self.db, lane="mirror"))
        self.assertEqual(self.transport.call_count, 1)

    def test_exact_post_handoff_uses_no_cookies_or_recursive_fallback(self):
        self.transport.side_effect = [UpstreamError(500), {"status": row("71"), "replies": []}]
        queue(self.db, "status", "1", {"source": "fxembed", "id": "71"})
        jobs.process(self.db, jobs.claim(self.db, lane="source"))
        self.assertEqual(
            self.transport.call_args.args,
            (MIRROR + "/2/conversation/71", {"ranking_mode": "likes", "cursor": None}, {}),
        )
        self.assertEqual(dashboard(self.db, {})["jobs"][0]["mirror"]["state"], "handoff")
        self.assertEqual(feed(self.db, {})["total"], 1)

    def test_denied_requests_and_cursor_not_switched(self):
        for exc, cursor in [
            (UpstreamError(429), None),
            (UpstreamError(503, 70), None),
            (UpstreamError(403), None),
            (UpstreamError(500), "page"),
        ]:
            self.transport.reset_mock()
            self.transport.side_effect = exc
            with self.assertRaises(UpstreamError):
                sources.fetch_page("fxembed", "status", "22", cursor)
            self.assertEqual(self.transport.call_count, 1)

    def test_temporary_error_is_not_masked_by_guest_404(self):
        self.transport.side_effect = [UpstreamError(500), UpstreamError(404)] * 3
        with self.assertRaises(UpstreamError) as failure:
            sources.fetch_page("fxembed", "status", "22", None)
        self.assertEqual(failure.exception.status, 500)

    def test_host_pacing_is_independent(self):
        waiting, finished = threading.Event(), threading.Event()

        def sleep(seconds):
            waiting.set()
            finished.wait(2)

        with (
            patch.object(sources, "_next_request", {}),
            patch("worker.sources.time.sleep", side_effect=sleep),
        ):
            sources.pace(PRIMARY)
            with ThreadPoolExecutor(2) as pool:
                first = pool.submit(sources.pace, PRIMARY)
                self.assertTrue(waiting.wait(1))
                try:
                    pool.submit(sources.pace, MIRROR).result(timeout=0.5)
                finally:
                    finished.set()
                first.result()

    def test_public_throttle_rechecks_queued_traffic_before_another_request(self):
        with (
            patch("worker.sources._pause_until", 0),
            patch("worker.sources.pace"),
            patch("worker.sources._request_json", return_value={"code": 429}) as raw,
        ):
            for origin in (PRIMARY, MIRROR):
                with self.assertRaises(UpstreamError) as failure:
                    self.original(origin + "/2/profile/folio", {}, {})
                self.assertEqual(failure.exception.status, 429)
            self.assertEqual(raw.call_count, 1)

    def test_mirrored_reply_cursor_stays_with_its_issuer(self):
        self.transport.side_effect = [
            UpstreamError(500),
            {
                "status": {**row("71"), "replies": 1},
                "replies": [],
                "cursor": {"bottom": "secondary-cursor"},
            },
            {"status": None, "replies": [{**row("72"), "replying_to": {"status": "71"}}]},
        ]
        queue(self.db, "status", "post", {"source": "fxembed", "id": "71"})
        jobs.process(self.db, jobs.claim(self.db, lane="source"))
        self.db.execute("update jobs set run_after=now()")
        jobs.process(self.db, jobs.claim(self.db, lane="source"))
        self.assertEqual(self.transport.call_args.args[0], MIRROR + "/2/conversation/71")
        self.assertEqual(self.transport.call_args.args[1]["cursor"], "secondary-cursor")

    def test_primary_failure_survives_anonymous_profile_miss(self):
        self.transport.side_effect = [UpstreamError(500), UpstreamError(404)]
        with self.assertRaises(UpstreamError) as error:
            sources.public_profile("folio")
        self.assertEqual(error.exception.status, 500)

    def test_mirror_skips_protected_and_unrelated_content(self):
        self.stalled()
        self.transport.return_value = {
            "results": [{**row("1"), "author": {"id": "9", "protected": True}}, row("3", "72")]
        }
        jobs.process_mirror(self.db, self.take())
        self.assertEqual(feed(self.db, {})["total"], 0)

    def test_parallel_ticks_use_distinct_owners_and_do_not_wait_on_the_other_transport(self):
        from uuid import uuid4

        names = [uuid4().hex[:12], uuid4().hex[:12]]
        self.assertTrue(self.db.info.dbname.startswith(("xarchive_test_", "xarchive_checks_")))
        enqueue(self.db, [("handle", name) for name in names])
        jobs.schedule(self.db)
        self.db.commit()
        try:
            both = threading.Barrier(2)
            started = []

            def simultaneous(url, params, headers):
                name = url.rsplit("/", 1)[1]
                started.append((url.split("/2/")[0], name))
                both.wait(5)
                # Stop after proving overlap, before any profile writes.
                raise jobs.LostLease()

            self.transport.side_effect = simultaneous
            with ThreadPoolExecutor(2) as pool:
                work = [pool.submit(jobs.tick, lane=lane) for lane in ("source", "mirror")]
                self.assertTrue(all(w.result(timeout=10) for w in work))
            self.assertEqual({origin for origin, name in started}, {PRIMARY, MIRROR})
            self.assertEqual({name for origin, name in started}, set(names))
        finally:
            self.db.rollback()
            self.db.execute("DELETE FROM jobs WHERE payload->>'handle'=ANY(%s)", (names,))
            self.db.execute("DELETE FROM targets WHERE handle=ANY(%s)", (names,))
            self.db.commit()
