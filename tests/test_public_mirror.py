import threading
from concurrent.futures import ThreadPoolExecutor
from unittest import TestCase
from unittest.mock import patch

from worker import jobs, mirror_progress, sources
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

    def test_repeated_mirror_misses_prefer_primary_until_a_probe(self):
        from worker import queue_metrics
        with patch.object(queue_metrics, "_mirror_health", queue_metrics.MirrorHealth()), \
             patch.object(queue_metrics.time, "monotonic", return_value=200) as clock:
            queue(self.db, "status", "mirror-health", {"source": "fxembed", "id": "42"})
            for _ in range(8):
                queue_metrics._mirror_health.observe(False)
            self.assertIsNone(jobs.claim(self.db, lane="mirror"))
            self.assertIsNotNone(jobs.claim(self.db, lane="source"))
            queue(self.db, "status", "mirror-probe", {"source": "fxembed", "id": "43"})
            clock.return_value += 301
            self.assertEqual(self.take()["payload"]["id"], "43")

    def test_three_accounts_can_start_together_but_only_a_single_lease_per_account(self):
        enqueue(self.db, [("handle", "folio"), ("handle", "another"), ("handle", "later")])
        jobs.schedule(self.db)
        first = jobs.claim(self.db, lane="source")
        self.assertIsNotNone(first)
        queue(self.db, "timeline", "sweep", {**first["payload"], "backlog": True}, priority=1)
        second = self.take()
        self.assertNotEqual(first["payload"]["handle"], second["payload"]["handle"])
        third = jobs.claim(self.db, lane="source")
        self.assertEqual({j["payload"]["handle"] for j in (first, second, third)}, {"folio", "another", "later"})
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.assertIsNone(jobs.claim(self.db, lane="mirror"))
        self.assertIn("mirror", jobs.queue_lanes())

    def test_healthy_bound_accounts_work_on_both_hosts_without_waiting_for_a_failure(self):
        self.stalled()
        self.db.execute("UPDATE jobs SET last_error_code=NULL,attempts=0")
        self.db.execute("""INSERT INTO targets(handle,source,state,user_id)
                        VALUES ('next','fxembed','syncing','91')""")
        queue(
            self.db,
            "timeline",
            "another",
            {"handle": "next", "source": "fxembed", "scope": "another", "anchorUserId": "91"},
        )
        a = jobs.claim(self.db, lane="source")
        b = self.take()
        self.assertNotEqual(a["payload"]["handle"], b["payload"]["handle"])
        self.assertTrue(b["lease_owner"].startswith("mirror-"))
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.assertEqual(b["attempts"], 0)

    def test_unrelated_official_limit_still_allows_guest_work_and_independent_pagination(self):
        self.stalled()
        self.db.execute("insert into provider_cooldowns values ('fxembed',now()+interval '1 hour')")
        self.db.execute("insert into public_supplements values ('9',now()-interval '2 hours')")
        self.db.execute("update jobs set run_after=now()+interval '20 minutes'")
        self.transport.return_value = {"results": [row("110")], "cursor": {"bottom": "guest-a"}}
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        jobs.process_mirror(self.db, self.take())
        self.transport.return_value = {"results": [row("111")]}
        jobs.process_mirror(self.db, self.take())
        self.assertEqual(self.transport.call_args.args[1]["cursor"], "guest-a")
        self.assertIsNone(jobs.claim(self.db, lane="mirror"))
        self.assertEqual(feed(self.db, {})["total"], 2)
        checkpoint = self.db.execute("""select attempts, run_after>now() deferred, cursor
                from jobs join source_progress on scope='abc:fxembed' where dedupe_key='abc'""").fetchone()
        self.assertEqual(checkpoint, dict(attempts=3, deferred=True, cursor="private-cursor"))

    def test_entirely_filtered_page_preserves_cursor_and_skips_writes(self):
        self.stalled()
        self.db.execute("insert into provider_cooldowns values ('fxembed',now()+interval '1 hour')")
        self.db.execute("insert into public_supplements values ('9',now()-interval '2 hours')")
        self.db.execute("update jobs set run_after=now()+interval '20 minutes'")
        self.db.execute("update targets set capture_policy=jsonb_build_object('original',false)")
        self.transport.return_value = {"results": [row("110")], "cursor": {"bottom": "guest-a"}}
        jobs.process_mirror(self.db, self.take())
        self.assertEqual(feed(self.db, {})["total"], 0)
        self.db.execute("update targets set capture_policy='{}'")
        self.transport.return_value = {"results": [row("111")]}
        jobs.process_mirror(self.db, self.take())
        self.assertEqual(self.transport.call_args.args[1]["cursor"], "guest-a")
        self.assertEqual(feed(self.db, {})["total"], 1)

    def test_mirror_failure_retries_same_guest_cursor_not_head_and_never_charges_primary(self):
        self.stalled()
        self.cool_primary()
        self.transport.side_effect = [
            {"results": [row("120")], "cursor": {"bottom": "stay-here"}},
            UpstreamError(500),
            {"results": [row("121")]},
        ]
        jobs.process_mirror(self.db, self.take())
        jobs.process_mirror(self.db, self.take())
        self.assertIsNone(jobs.claim(self.db, lane="mirror"))
        self.db.execute("update public_mirror_progress set retry_at=now()")
        jobs.process_mirror(self.db, self.take())
        self.assertEqual(
            [c.args[1].get("cursor") for c in self.transport.call_args_list],
            [None, "stay-here", "stay-here"],
        )
        self.assertIsNone(jobs.claim(self.db, lane="mirror"))
        self.db.execute("delete from timeline_health")
        job = jobs.claim(self.db, lane="source")
        self.assertEqual(job["attempts"], 4)
        self.transport.side_effect = None
        self.transport.return_value = {"results": [row("120"), row("122")]}
        jobs.process(self.db, job)
        self.assertEqual(self.transport.call_args.args[1]["cursor"], "private-cursor")
        self.assertEqual(feed(self.db, {})["total"], 3)

    def test_mirror_limits_never_spend_cursor_failure_budget(self):
        self.stalled()
        saved = {"page": {"token": "stay-here"}, "failures": 1}
        for wait in (60, 30, 0):
            mirror_progress.save(
                self.db,
                "9",
                "statuses",
                saved,
                None,
                None,
                0,
                retry=not wait,
                limited=wait,
                budget=25,
            )
            saved = mirror_progress.checkpoint(self.db, "9", "statuses")
        self.assertEqual(saved["failures"], 2)
        self.assertEqual(saved["page"]["token"], "stay-here")

    def test_mirror_backoff_starts_after_request_finishes(self):
        self.stalled()
        earliest = self.db.execute(
            "SELECT clock_timestamp()+interval '60 seconds' AS deadline"
        ).fetchone()["deadline"]
        mirror_progress.save(
            self.db, "9", "statuses", {}, None, None, 0, retry=True, limited=0, budget=25
        )
        deadline = self.db.execute(
            "SELECT retry_at FROM public_mirror_progress WHERE user_id='9'"
        ).fetchone()["retry_at"]
        self.assertGreaterEqual(deadline, earliest)

    def test_guest_progress_shared_across_backlog_jobs_but_not_lists(self):
        self.stalled()
        self.cool_primary()
        self.transport.return_value = {"results": [row("114")], "cursor": {"bottom": "guest-n"}}
        jobs.process_mirror(self.db, self.take())
        self.db.execute("update jobs set state='paused',last_error_code='manual_pause'")
        queue(
            self.db,
            "timeline",
            "new",
            {
                "source": "fxembed",
                "scope": "new",
                "handle": "folio",
                "anchorUserId": "9",
                "profileRoute": "media",
                "backlog": True,
            },
        )
        self.transport.return_value = {"results": [row("115")]}
        jobs.process_mirror(self.db, self.take())
        self.assertIsNone(self.transport.call_args.args[1]["cursor"])
        self.assertTrue(self.transport.call_args.args[0].endswith("/media"))
        self.db.execute("update jobs set state='ready',last_error_code='http_500' where dedupe_key='abc'")
        jobs.process_mirror(self.db, self.take())
        self.assertEqual(self.transport.call_args.args[1]["cursor"], "guest-n")

    def test_post_only_queues_use_both_hosts_and_continuations_wait_for_their_issuer(self):
        for pid in ("201", "202"):
            queue(self.db, "status", "post-" + pid, {"source": "fxembed", "id": pid})
        first = jobs.claim(self.db, lane="source")
        other = self.take()
        self.assertNotEqual(first["payload"]["id"], other["payload"]["id"])
        self.assertEqual(other["attempts"], 1)
        pid = other["payload"]["id"]
        self.transport.return_value = {
            "status": {**row(pid), "replies": 1},
            "replies": [],
            "cursor": {"bottom": "only-on-mirror"},
        }
        jobs.process(self.db, other)
        self.assertTrue(self.transport.call_args.args[0].startswith(MIRROR))
        self.db.execute("update jobs set run_after=now()")
        self.db.execute(
            "insert into provider_cooldowns values ('fxembed_mirror',now()+interval '5 minutes')"
        )
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.assertIsNone(jobs.claim(self.db, lane="mirror"))
        self.db.execute("update provider_cooldowns set provider='fxembed'")
        task = jobs.claim(self.db, lane="source")
        self.assertEqual(task["job_id"], other["job_id"])
        self.transport.return_value = {
            "status": None,
            "replies": [{**row("203"), "replying_to": {"status": pid}}],
        }
        jobs.process(self.db, task)
        self.assertTrue(self.transport.call_args.args[0].startswith(MIRROR))
        self.assertEqual(self.transport.call_args.args[1]["cursor"], "only-on-mirror")

    def test_real_limit_gates_same_target_and_not_unrelated_work_on_healthy_host(self):
        self.stalled()
        self.transport.side_effect = UpstreamError(429, 700)
        jobs.process_mirror(self.db, self.take())
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        queue(self.db, "status", "other", {"source": "fxembed", "id": "302"})
        job = jobs.claim(self.db, lane="source")
        self.assertEqual(job["payload"]["id"], "302")
        self.assertEqual(
            self.db.execute("select provider from provider_cooldowns").fetchone()["provider"],
            "fxembed_mirror",
        )

    def test_refused_or_private_targets_do_not_enter_mixed_post_queue(self):
        for i, p in enumerate(
            [{"privateUid": "9"}, {"mark": "liked"}, {"replyQueue": True, "userId": "9"}]
        ):
            queue(self.db, "status", "q" + str(i), {"source": "fxembed", "id": str(100 + i), **p})
        self.db.execute("insert into protected_authors(user_id,handle) values ('9','folio')")
        self.assertIsNone(jobs.claim(self.db, lane="mirror"))

    def test_mirror_wait_before_dispatch_leaves_primary_eligible(self):
        self.stalled()
        j = self.take()
        j["_mirrorLease"] = True
        until = self.db.execute("select now()+interval '30 minutes' as until").fetchone()["until"]
        jobs.handle_failure(self.db, j, jobs.provider_limit.Waiting(until))
        self.assertIsNotNone(jobs.claim(self.db, lane="source"))

    def test_healthy_replies_and_ordinary_lists_use_independent_issuer_positions(self):
        self.stalled()
        self.db.execute("""update jobs set attempts=0,last_error_code=null,
            payload=payload||'{"profileRoute":"replies"}'::jsonb""")
        self.transport.side_effect = [
            {"results": [row("501")], "cursor": {"bottom": "guest-1"}},
            {"results": [row("502")], "cursor": {"bottom": "reply-2"}},
            {"results": [row("503")], "cursor": {"bottom": "guest-2"}},
        ]
        jobs.process_mirror(self.db, self.take())
        self.assertIsNone(jobs.claim(self.db, lane="mirror"))
        jobs.process(self.db, jobs.claim(self.db, lane="source"))
        self.db.execute("update jobs set run_after=now()")
        # All steps in this test run inside one transaction, so now() is frozen.
        self.db.execute("update source_progress set updated_at=clock_timestamp()")
        jobs.process_mirror(self.db, self.take())
        self.assertEqual(
            [
                (args.args[0].split("/2/")[0], args.args[1].get("cursor"))
                for args in self.transport.call_args_list
            ],
            [(MIRROR, None), (PRIMARY, "private-cursor"), (MIRROR, "guest-1")],
        )
        self.assertEqual(
            self.db.execute("select cursor from source_progress").fetchone()["cursor"], "reply-2"
        )
        self.assertEqual(feed(self.db, {})["total"], 3)

    def test_primary_retry_after_keeps_only_its_owner_off_the_mirror(self):
        self.stalled()
        task = jobs.claim(self.db, lane="source")
        jobs.handle_failure(self.db, task, UpstreamError(503, 320))
        self.db.execute("update jobs set run_after=now()")
        self.assertIsNone(jobs.claim(self.db, lane="mirror"))
        queue(self.db, "status", "clear", {"source": "fxembed", "id": "501"})
        self.assertEqual(self.take()["payload"]["id"], "501")

    def test_unbound_access_refusal_never_replays_on_the_other_host(self):
        enqueue(self.db, [("handle", "folio")])
        jobs.schedule(self.db)
        j = self.take()
        self.transport.side_effect = UpstreamError(403)
        with self.assertRaises(UpstreamError) as denied:
            jobs.process_mirror(self.db, j)
        jobs.handle_failure(self.db, j, denied.exception)
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.assertIsNone(jobs.claim(self.db, lane="mirror"))
        self.assertEqual(self.transport.call_count, 1)

    def test_mirror_checks_a_new_head_incrementally_after_empty_change(self):
        self.stalled()
        self.cool_primary()
        self.transport.return_value = {"results": [row("101"), row("102")]}
        jobs.process_mirror(self.db, self.take())
        self.assertIsNone(jobs.claim(self.db, lane="mirror"))
        self.db.execute("update public_mirror_progress set retry_at=now()")
        self.transport.return_value = {
            "results": [row("103"), row("101"), row("102")],
            "cursor": {"bottom": "joined"},
        }
        jobs.process_mirror(self.db, self.take())
        self.assertIsNone(jobs.claim(self.db, lane="mirror"))
        self.assertEqual(feed(self.db, {})["total"], 3)
        self.assertEqual(
            self.db.execute("select page from public_mirror_progress").fetchone()["page"], None
        )

    def test_mirror_profile_handoff_is_not_an_attempt_or_new_job(self):
        enqueue(self.db, [("handle", "folio")])
        jobs.schedule(self.db)
        job = self.take()
        self.transport.return_value = {"user": {"id": "9", "screen_name": "folio"}}
        jobs.process_mirror(self.db, job)
        self.transport.assert_called_once_with(MIRROR + "/2/profile/folio", {"about_account": "1"}, {})
        self.assertEqual(self.db.execute("select user_id from targets").fetchone()["user_id"], "9")
        self.assertIsNone(jobs.claim(self.db, lane="mirror"))
        task = jobs.claim(self.db, lane="source")
        self.assertEqual((task["job_id"], task["attempts"]), (job["job_id"], 1))
        self.transport.return_value = {"results": [row("101")]}
        jobs.process(self.db, task)
        self.assertEqual(self.transport.call_args.args[0], PRIMARY + "/2/profile/id:9/statuses")
        self.assertEqual(feed(self.db, {})["total"], 1)
        self.assertTrue(dashboard(self.db, {})["dualSource"])

    def test_bound_mirror_head_denial_including_retry_after_never_hands_off(self):
        self.stalled()
        self.db.execute("delete from source_progress")
        self.db.execute("update jobs set attempts=0,last_error_code=null")
        task = self.take()
        self.transport.side_effect = UpstreamError(403, 180)
        with self.assertRaises(UpstreamError) as denied:
            jobs.process_mirror(self.db, task)
        jobs.handle_failure(self.db, task, denied.exception)
        row = self.db.execute("select state,last_error_code from jobs").fetchone()
        self.assertEqual(row, {"state": "paused", "last_error_code": "http_403"})
        self.assertEqual(
            self.db.execute("select provider from provider_cooldowns").fetchone()["provider"],
            "fxembed_mirror",
        )

    def test_protection_between_mirrored_comment_pages_prevents_dispatch_even_on_primary(self):
        queue(self.db, "status", "post", {"id": "73", "source": "fxembed"})
        self.transport.return_value = {
            "status": {**row("73"), "replies": 2},
            "replies": [],
            "cursor": {"bottom": "secret-next"},
        }
        jobs.process(self.db, self.take())
        self.db.execute("update jobs set run_after=now()")
        self.db.execute("insert into protected_authors(user_id,handle) values ('9','folio')")
        self.assertIsNone(jobs.claim(self.db, lane="mirror"))
        task = jobs.claim(self.db, lane="source")
        jobs.process(self.db, task)
        self.assertEqual(self.transport.call_count, 1)
        self.assertEqual(self.db.execute("select state from jobs").fetchone()["state"], "paused")
        self.assertEqual(
            self.db.execute("select cursor from source_progress").fetchone()["cursor"], "secret-next"
        )

    def test_manual_post_and_known_owner_cannot_lease_on_both_hosts(self):
        queue(self.db, "status", "post", {"id": "73", "source": "fxembed"})
        self.transport.return_value = {"status": row("73"), "replies": []}
        jobs.process(self.db, self.take())
        self.stalled()
        job = jobs.claim(self.db, lane="source")
        self.assertEqual(job["job_type"], "timeline")
        queue(self.db, "status", "recheck", {"id": "73", "source": "fxembed"})
        self.assertIsNone(jobs.claim(self.db, lane="mirror"))

    def test_unsent_mirror_first_post_refunds_lease_and_does_not_hold_primary(self):
        queue(self.db, "status", "post", {"id": "73", "source": "fxembed"})
        task = self.take()
        until = self.db.execute("select now()+interval '30 minutes' as until").fetchone()["until"]
        jobs.handle_failure(self.db, task, jobs.provider_limit.Waiting(until, provider="fxembed_mirror"))
        self.assertEqual(jobs.claim(self.db, lane="source")["attempts"], 1)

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
        self.enterContext(patch.dict("os.environ", {"ARCHIVE_PAGES_PER_RUN":"3"}))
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
        self.db.execute("update public_mirror_progress set retry_at=now()")
        self.transport.return_value={"results":[row("104")]}
        jobs.process_mirror(self.db,self.take())
        self.assertEqual(self.transport.call_args.args[1]["cursor"],"guest-3")
        self.assertEqual(feed(self.db,{})["total"],4)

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

    def test_guest_empty_page_can_pass_one_filter_boundary_without_an_infinite_loop(self):
        self.stalled()
        self.cool_primary()
        self.transport.side_effect = [
            {"results": [], "cursor": {"bottom": "sparse"}},
            {"results": [row("55")], "cursor": {"bottom": "after"}},
            {"results": [], "cursor": {"bottom": "last"}},
            {"results": [], "cursor": {"bottom": "stop"}},
        ]
        for _ in range(4):
            jobs.process_mirror(self.db, self.take())
        self.assertIsNone(jobs.claim(self.db, lane="mirror"))
        self.assertEqual(feed(self.db, {})["total"], 1)
        self.assertEqual(
            [c.args[1].get("cursor") for c in self.transport.call_args_list],
            [None, "sparse", "after", "last"],
        )
        self.assertNotIn("sparse", str(dashboard(self.db, {})))

    def test_mirror_continuation_rechecks_host_and_honors_mirror_pause(self):
        self.stalled()
        self.cool_primary()
        self.transport.return_value = {"results": [row("111")], "cursor": {"bottom": "guest-a"}}
        jobs.process_mirror(self.db, self.take())
        self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed_mirror',now()+interval '5 minutes')")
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

    def test_rate_limit_applies_to_same_job_on_both_hosts(self):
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

    def test_reply_cursor_never_moves_to_a_reconfigured_guest_domain(self):
        self.transport.return_value = {
            "status": {**row("71"), "replies": 1}, "replies": [], "cursor": {"bottom": "private-token"}
        }
        queue(self.db, "status", "post", {"source": "fxembed", "id": "71"})
        jobs.process(self.db, self.take())
        self.db.execute("UPDATE jobs SET run_after=now()")
        with patch.dict("os.environ", {"FXEMBED_SECONDARY_ORIGIN": "https://other.example.org"}):
            job = jobs.claim(self.db, lane="source")
            with self.assertRaises(sources.SourceError) as denied:
                jobs.process(self.db, job)
        self.assertEqual(denied.exception.code, "profile_origin_invalid")
        self.transport.assert_called_once()

    def _disable_mirror_with_pending_replies(self):
        self.transport.return_value = {
            "status": {**row("71"), "replies": 3},
            "replies": [{**row(pid), "replying_to": {"status": "71"}} for pid in ("72", "73")],
            "cursor": {"bottom": "mirror-token"},
        }
        queue(self.db, "status", "post", {"source": "fxembed", "id": "71"})
        jobs.process(self.db, self.take())
        self.assertEqual(self.transport.call_args.args[0], MIRROR + "/2/conversation/71")
        self.transport.reset_mock()
        self.db.execute("UPDATE jobs SET run_after=now()")
        self.enterContext(patch.dict("os.environ", {"FXEMBED_MIRROR_ENABLED": "0"}))

    def test_disabled_mirror_restarts_on_official_without_losing_saved_replies(self):
        self._disable_mirror_with_pending_replies()
        self.transport.side_effect = [
            {"status": {**row("71"), "replies": 3},
             "replies": [{**row("72"), "replying_to": {"status": "71"}}], "cursor": {"bottom": "one"}},
            {"status": None,
             "replies": [{**row("73"), "replying_to": {"status": "71"}}], "cursor": {"bottom": "two"}},
            {"status": None, "replies": [{**row("74"), "replying_to": {"status": "71"}}]},
        ]
        for cursor in (None, "one", "two"):
            jobs.process(self.db, jobs.claim(self.db, lane="source"))
            url, params = self.transport.call_args.args[:2]
            self.assertEqual(url, PRIMARY + "/2/conversation/71")
            self.assertEqual(params.get("cursor"), cursor)
            self.db.execute("UPDATE jobs SET run_after=now()")
        progress = self.db.execute("SELECT * FROM source_progress").fetchone()
        self.assertEqual(progress["reply_ids"], ["72", "73", "74"])
        self.assertEqual(progress["seen"], ["one", "two"])
        job = self.db.execute("SELECT state,payload FROM jobs WHERE job_type='status'").fetchone()
        self.assertEqual(job["state"], "succeeded")
        self.assertFalse(job["payload"].get("mirrorCursor"))
        self.assertNotIn("mirrorIssuer", job["payload"])
        self.assertNotIn("replyTraversal", job["payload"])

    def test_disabled_mirror_checks_official_cooldown_before_resume(self):
        self._disable_mirror_with_pending_replies()
        self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed',now()+interval '1 hour')")
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.assertIsNone(jobs.claim(self.db, lane="mirror"))
        self.db.execute("UPDATE provider_cooldowns SET provider='fxembed_mirror'")
        self.assertIsNotNone(jobs.claim(self.db, lane="source"))

    def test_failed_official_restart_keeps_the_mirror_checkpoint(self):
        self._disable_mirror_with_pending_replies()
        self.transport.side_effect = UpstreamError(429)
        with patch.dict("os.environ", {"FXEMBED_MIRROR_ENABLED": "1", "FXEMBED_SECONDARY_ORIGIN": ""}):
            with self.assertRaises(UpstreamError):
                jobs.process(self.db, jobs.claim(self.db, lane="source"))
        self.transport.assert_called_once()
        self.assertIsNone(self.transport.call_args.args[1].get("cursor"))
        progress = self.db.execute("SELECT cursor,reply_ids FROM source_progress").fetchone()
        self.assertEqual(progress, {"cursor": "mirror-token", "reply_ids": ["72", "73"]})
        job = self.db.execute("SELECT payload FROM jobs WHERE job_type='status'").fetchone()
        self.assertTrue(job["payload"]["mirrorCursor"])
        self.assertIn("mirrorIssuer", job["payload"])

    def test_disabled_mirror_does_not_delay_checkpoint_recovery_or_manual_promotion(self):
        from worker.force_run import force_run

        self._disable_mirror_with_pending_replies()
        self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed_mirror',now()+interval '1 hour')")
        self.db.execute("UPDATE jobs SET state='paused',last_error_code='page_budget' WHERE job_type='status'")
        jobs.public_recovery.resume_checkpoints(self.db)
        job = self.db.execute("SELECT state FROM jobs WHERE job_type='status'").fetchone()
        self.assertEqual(job["state"], "ready")
        result = force_run(self.db, {"filter": "queued"})
        self.assertEqual(result, {"queued": 1, "waiting": 0, "skipped": 0})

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
