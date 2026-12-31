from contextlib import nullcontext
from unittest import TestCase
from unittest.mock import patch

from worker import jobs
from worker.api import app
from worker.database import connect
from worker.ingest import exclude, ingest_page, queue
from worker.media import UpstreamError
from worker.remote_state import mark_protected


class ForceRunTests(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.enterContext(patch("worker.api.connect", return_value=nullcontext(self.db)))
        self.client = app.test_client()

    def request(self, category, jid=None, status=202):
        data = {"filter": category}
        if jid is not None:
            data["id"] = str(jid)
        response = self.client.post("/api/jobs/force-run", json=data)
        self.assertEqual(response.status_code, status, response.json)
        return response.json

    def seed(self, key, *, error=None, state="ready", progress=None, cursor=None, **extra):
        kind = "timeline" if "handle" in extra else "status"
        if kind == "timeline":
            self.db.execute(
                """INSERT INTO targets(handle,user_id,source,state,next_sync)
                   VALUES (%s,%s,'fxembed',%s,now()+interval '1 hour') ON CONFLICT DO NOTHING""",
                (
                    extra["handle"],
                    extra.get("anchorUserId"),
                    "waiting" if state == "succeeded" else "syncing",
                ),
            )
        else:
            extra.setdefault("id", key)
        queue(self.db, kind, key, {"source": "fxembed", "scope": key, **extra})
        if progress:
            self.db.execute(
                """INSERT INTO source_progress(scope,state,cursor,pages,provider,mode,target)
                             VALUES (%s,%s,%s,5,'fxembed',%s,%s)""",
                (key + ":fxembed", progress, cursor, kind, extra.get("handle", key)),
            )
        return self.db.execute(
            """UPDATE jobs SET run_after=now()+interval '2 hours',last_error_code=%s,state=%s,attempts=%s
               WHERE dedupe_key=%s RETURNING job_id""",
            (error, state, int(bool(error)), key),
        ).fetchone()["job_id"]

    def test_queue_matches_filter_across_pages_and_one_manual_turn_precedes_batch(self):
        ids = [self.seed(str(i)) for i in range(1, 35)]
        retry = self.seed("50", error="http_500")
        self.assertEqual(self.request("queued"), {"queued": 34, "skipped": 0, "waiting": 0})
        self.assertEqual(self.request("queued")["queued"], 0)
        self.request("queued", retry, 409)
        self.assertEqual(self.request("retry")["queued"], 1)
        self.assertEqual(self.request("active", ids[-1])["queued"], 1)
        task = jobs.claim(self.db, lane="source")
        self.assertEqual(task["job_id"], ids[-1])
        self.assertNotIn("forceNext", task["payload"])
        self.request("active", ids[-1], 409)
        jobs.fence(self.db, task)
        self.assertEqual(self.db.execute("SELECT count(*) AS n FROM jobs").fetchone()["n"], 35)

    def test_force_run_reports_the_actual_checkpoint_issuer_gate(self):
        from test_source_manager import replica

        from worker import source_registry

        catalogue = source_registry.validate({"version": 1, "sources": [replica("north")]})
        self.enterContext(patch.dict("os.environ", FXEMBED_MIRROR_ENABLED="1"))
        self.enterContext(patch.object(source_registry, "installed", return_value=catalogue))
        peer = catalogue["north"]
        for held in (peer.series, "official"):
            with self.subTest(held=held), self.db.transaction(force_rollback=True):
                self.seed("book", handle="folio", anchorUserId="7", progress="in_progress",
                          cursor="held", readerIssuer=peer.issuer, profileRoute="replies", error="http_500")
                self.db.execute("""INSERT INTO timeline_health(source,route,pagination,retry_at)
                    VALUES (%s,'replies',true,now()+interval '5 minutes')""", (held,))
                self.assertEqual(self.request("retry"), {"queued": 1, "waiting": int(held == peer.series), "skipped": 0})
                self.assertEqual(jobs.claim(self.db, lane="source") is None, held == peer.series)

    def test_new_manual_head_only_waits_when_its_configured_capability_is_cold(self):
        from test_source_manager import replica

        from worker import source_registry

        settings = source_registry.validate({"version": 1, "sources": [
            {"id": "official", "operations": ["profile"]}, replica("north", operations=["replies"])
        ]})
        self.enterContext(patch.dict("os.environ", FXEMBED_MIRROR_ENABLED="1"))
        self.enterContext(patch.object(source_registry, "installed", return_value=settings))
        for held in (settings["north"].series, "official"):
            with self.subTest(held=held), self.db.transaction(force_rollback=True):
                self.seed("book", handle="folio", anchorUserId="7", error="http_500")
                self.db.execute("""INSERT INTO timeline_health(source,route,pagination,retry_at)
                    VALUES (%s,'replies',false,now()+interval '5 minutes')""", (held,))
                waiting = held == settings["north"].series
                self.assertEqual(self.request("retry"), {"queued": 1, "waiting": int(waiting), "skipped": 0})
                self.assertEqual(jobs.claim(self.db, lane="source") is None, waiting)

    def test_limit_and_explicit_wait_survive_promotion(self):
        self.seed("11", error="http_429")
        self.seed("12", error="http_500")
        self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed',now()+interval '3 hours')")
        self.assertEqual(self.request("retry"), {"queued": 2, "waiting": 2, "skipped": 0})
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.db.execute("DELETE FROM provider_cooldowns")
        self.assertEqual(jobs.claim(self.db, lane="source")["payload"]["id"], "12")
        self.assertIsNone(jobs.claim(self.db, lane="source"))

    @patch("worker.pool_client.enabled", return_value=True)
    def test_only_explicit_wait_counts_when_alternate_can_take_the_retry(self, _):
        self.seed("11", error="http_429")
        self.seed("12", error="http_500")
        self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed',now()+interval '3 hours')")
        self.assertEqual(self.request("retry"), {"queued": 2, "waiting": 1, "skipped": 0})
        self.assertEqual(jobs.claim(self.db, lane="pool")["payload"]["id"], "12")
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.db.execute("UPDATE jobs SET run_after=now() WHERE payload->>'id'='11'")
        self.assertEqual(jobs.claim(self.db, lane="pool")["payload"]["id"], "11")

    def test_partial_starts_best_route_once_and_preserves_completed_snapshot(self):
        old = self.seed(
            "old",
            state="succeeded",
            progress="media_only",
            handle="sample",
            anchorUserId="37",
            profileRoute="media",
            pool={"listing": True},
        )
        self.assertEqual(self.request("partial", old)["queued"], 1)
        self.assertEqual(self.request("partial")["queued"], 0)
        task = jobs.claim(self.db, lane="source")
        self.assertNotEqual(task["job_id"], old)
        self.assertEqual(task["payload"]["coverageCheck"], "media_only")
        self.assertNotIn("profileRoute", task["payload"])
        self.assertNotIn("pool", task["payload"])
        with patch("worker.sources.request_json", return_value={"results": []}) as upstream:
            jobs.process(self.db, task)
        self.assertEqual(upstream.call_args_list[0].args[1]["with_replies"], "true")
        self.assertEqual(
            self.db.execute("SELECT state FROM jobs WHERE job_id=%s", (old,)).fetchone()["state"],
            "succeeded",
        )

    def test_partial_head_does_not_resume_stale_media_cursor(self):
        old = self.seed(
            "retained",
            state="succeeded",
            progress="media_only",
            cursor="media-old",
            handle="sample",
            anchorUserId="37",
            profileRoute="media",
            headRoute="media",
            forceNext="single",
        )
        self.assertEqual(self.request("partial", old)["queued"], 1)
        task = jobs.claim(self.db, lane="source")
        self.assertNotEqual(task["job_id"], old)
        self.assertEqual(task["payload"]["coverageCheck"], "media_only")
        self.assertNotIn("profileRoute", task["payload"])
        self.assertEqual(
            self.db.execute("SELECT cursor FROM source_progress WHERE scope='retained:fxembed'").fetchone()["cursor"],
            "media-old",
        )

    def test_partial_scan_keeps_the_saved_cursor_and_backlog_scope(self):
        job_id = self.seed(
            "scan",
            state="succeeded",
            progress="partial_scan",
            cursor="old-token",
            handle="reader",
            anchorUserId="38",
            backlog=True,
            profileRoute="media",
        )
        self.assertEqual(self.request("partial")["queued"], 1)
        task = jobs.claim(self.db, lane="source")
        self.assertEqual(task["job_id"], job_id)
        self.assertEqual(task["payload"]["scope"], "scan")
        self.assertEqual(
            self.db.execute("SELECT cursor FROM source_progress").fetchone()["cursor"],
            "old-token",
        )

    def test_history_for_same_user_can_queue_only_one_fresh_scan_and_leave_partial_tab(
        self,
    ):
        for key, route in (
            ("status-history", "statuses"),
            ("media-history", "media"),
            ("old-media", "media"),
        ):
            self.seed(
                key,
                state="succeeded",
                progress="posts_only",
                handle="sample",
                anchorUserId="37",
                profileRoute=route,
                backlog=True,
            )
        self.assertEqual(self.client.get("/api/crawl?filter=partial").json["counts"]["partial"], 3)
        self.assertEqual(self.request("partial")["queued"], 1)
        self.assertEqual(self.client.get("/api/crawl?filter=partial").json["counts"]["partial"], 0)
        self.assertEqual(
            self.db.execute("SELECT count(*) AS n FROM jobs WHERE state='ready'").fetchone()["n"],
            1,
        )
        self.assertEqual(
            self.db.execute("SELECT count(*) AS n FROM source_progress").fetchone()["n"],
            3,
        )

    def test_pending_explicit_permission_pauses_deletions_and_stale_owners_stay_untouched(
        self,
    ):
        self.seed("71", state="paused", error="http_401")
        self.seed("72", state="dead_letter", error="http_502")
        for i, error in enumerate(
            (
                "manual_pause",
                "sources_forbidden",
                "post_login_required",
                "post_restricted",
                "post_deleted",
                "reply_scope_changed",
            ),
            80,
        ):
            self.seed(str(i), state="paused", error=error)
        self.seed("92", state="paused", error="http_500", privateUid="18")
        self.seed("93", state="paused", error="http_500")
        exclude(self.db, "93")
        self.seed("94", state="paused", error="http_500", handle="secret", anchorUserId="4")
        mark_protected(self.db, "4", "secret")
        self.seed("95", state="paused", error="http_500", handle="former", anchorUserId="5")
        self.db.execute("UPDATE targets SET user_id='17' WHERE handle='former'")
        self.assertEqual(self.request("paused")["queued"], 2)
        self.assertEqual(self.request("paused")["queued"], 0)
        self.assertEqual(
            {r["dedupe_key"] for r in self.db.execute("SELECT dedupe_key FROM jobs WHERE state='ready'")},
            {"71", "72"},
        )

    def test_rejects_invalid_inputs_and_cannot_force_done_or_private(self):
        for category in ("all", "done", "private", "running", "bad"):
            self.request(category, status=400)
        self.request("partial", "1 or true", 400)
        self.request("queued", "999999999999999999999", 400)
        job = self.seed("50", privateUid="55")
        self.request("queued", job, 409)

    def test_unknown_service_errors_allow_a_public_check_but_consensus_and_restrictions_do_not(
        self,
    ):
        for i, error in enumerate(
            (None, "unknown", "missing", "http_403", "pool_mixed", "MaxRetryError"), 50
        ):
            self.seed(str(i), state="paused", error=error)
        self.seed(
            "61",
            state="paused",
            error="http_403",
            publicReview={"denied": ["fxembed", "fxembed_pool"]},
        )
        self.seed("62", state="paused", error="sources_forbidden")
        self.seed("63", state="paused", error="manual_pause")
        self.seed("64", state="paused", error="profile_suspended")
        self.seed("65")
        self.db.execute("UPDATE jobs SET run_after=now() WHERE dedupe_key='65'")
        job = jobs.claim(self.db, lane="source")
        denied = UpstreamError(403)
        denied.pool_blocked = True
        jobs.handle_failure(self.db, job, denied)
        self.assertIn("拒绝", self.request("paused", job["job_id"], 409)["error"])
        self.assertEqual(self.request("paused")["queued"], 6)
        self.assertEqual(self.request("paused")["queued"], 0)

    def test_scope_recovery_requires_an_eligible_comment_parent_before_click(self):
        ingest_page(
            self.db,
            {
                "posts": [
                    {
                        "id": "54",
                        "text": "body",
                        "author": {"id": "18", "handle": "artist"},
                    }
                ]
            },
        )
        self.db.execute(
            "INSERT INTO targets(handle,user_id,state,source) VALUES ('artist','18','waiting','fxembed')"
        )
        jid = self.seed(
            "54",
            state="paused",
            error="reply_scope_changed",
            replyQueue=True,
            replyHandle="artist",
            userId="18",
        )
        self.db.execute("UPDATE targets SET state='disabled'")
        self.request("paused", jid, 409)
        self.db.execute("UPDATE targets SET state='waiting'")
        self.assertEqual(self.request("paused", jid)["queued"], 1)

    def missing_comment(self, pid, reason="unavailable", error="http_404"):
        ingest_page(
            self.db, {"posts": [{"id": pid, "text": "archived", "author": {"id": "18", "handle": "artist"}}]}
        )
        self.db.execute("""INSERT INTO targets(handle,user_id,state,source)
                            VALUES ('artist','18','waiting','fxembed') ON CONFLICT DO NOTHING""")
        if reason:
            self.db.execute("INSERT INTO remote_posts(post_id,reason) VALUES (%s,%s)", (pid, reason))
        return self.seed(pid, state="paused", error=error, replyQueue=True, replyHandle="artist", userId="18")

    def test_tagged_replies_are_not_offered_for_retry_even_before_scheduler_cleanup(self):
        from worker import crawl

        ids = [self.missing_comment(str(n), reason) for n, reason in
               enumerate(("unavailable", "deleted", "restricted"), 54)]
        self.db.execute("""UPDATE jobs SET payload=payload||'{"verifyMissing":true}'""")
        self.assertEqual(self.request("paused")["queued"], 0)
        for jid in ids:
            self.assertFalse(crawl.retry_job(self.db, jid))
        self.assertEqual(crawl.dashboard(self.db, {"filter": "paused"})["counts"]["paused"], 0)
        jobs.schedule(self.db)
        self.assertFalse(self.db.execute("SELECT FROM jobs WHERE state<>'succeeded' AND job_type='status'").fetchall())
        self.assertEqual(self.db.execute("SELECT count(*) n FROM remote_posts").fetchone()["n"], 3)
        self.assertEqual(self.db.execute("SELECT count(*) n FROM posts WHERE NOT is_stub").fetchone()["n"], 3)

    def test_gone_anchor_never_fetches_the_archived_post_or_strands_its_account(self):
        from worker import crawl

        self.missing_comment("54")
        self.assertEqual(crawl.enqueue_anchor(self.db, [("handle","another")], "54")["excluded"], 1)
        jid = self.seed("anchored", handle="another", anchorPostId="54")
        jobs.schedule(self.db)
        self.assertEqual(self.db.execute("SELECT state FROM jobs WHERE job_id=%s",(jid,)).fetchone()["state"],
                         "succeeded")
        other = self.db.execute("""SELECT payload FROM jobs WHERE state='ready'
                                 AND payload->>'handle'='another'""").fetchone()
        self.assertNotIn("anchorPostId", other["payload"])

    def test_confirmed_suspension_retires_only_bound_public_work(self):
        from worker import account_review, crawl

        jid = self.seed("park", handle="artist", anchorUserId="18", state="paused",
                        error="profile_suspected", reviewParked=True)
        self.seed("history", handle="artist", anchorUserId="18", backlog=True, state="ready")
        self.seed("other", handle="another", anchorUserId="19", state="ready")
        self.db.execute("UPDATE targets SET state='paused' WHERE handle='artist'")
        self.assertFalse(account_review.confirm_suspension(self.db, "artist", "19"))
        self.assertTrue(account_review.confirm_suspension(self.db, "artist", "18"))
        self.assertFalse(crawl.retry_job(self.db, jid))
        self.assertFalse(crawl.control_target(self.db, "artist", "resume"))
        jobs.schedule(self.db)
        self.assertEqual(crawl.dashboard(self.db, {"filter":"paused"})["counts"]["paused"], 0)
        self.assertEqual([r["dedupe_key"] for r in self.db.execute(
            "SELECT dedupe_key FROM jobs WHERE state='ready'")], ["other"])
        self.assertEqual(self.db.execute("SELECT reason FROM remote_accounts").fetchone()["reason"], "suspended")

    def test_finished_secondary_check_is_not_another_coverage_request(self):
        self.seed("limited", state="succeeded", progress="media_only", handle="sample", anchorUserId="37",
                  coverageReview={"source":"pool","route":"replies","outcome":"empty"})
        self.assertEqual(self.client.get("/api/crawl?filter=partial").json["counts"]["partial"], 0)
        self.assertEqual(self.request("partial")["queued"], 0)

    def test_stale_checkpoint_cannot_block_active_one_or_reappear_in_pending(self):
        from worker import crawl

        old = self.seed(
            "old", handle="artist", anchorUserId="18", backlog=True, state="dead_letter", error="http_500"
        )
        self.seed("head", handle="artist", anchorUserId="18", error="http_500")
        self.assertEqual(self.request("paused")["queued"], 0)
        result = crawl.dashboard(self.db, {"filter": "paused"})
        self.assertFalse(any(j["id"] == str(old) for j in result["jobs"]))

    def test_missing_reply_not_eligible_if_protected_or_excluded(self):
        self.missing_comment("54")
        self.missing_comment("55")
        exclude(self.db, "55")
        mark_protected(self.db, "18", "artist")
        self.assertEqual(self.request("paused")["queued"], 0)

    def test_auto_lease_cannot_bypass_remote_tag_added_during_wait(self):
        from worker import crawl

        jid = self.missing_comment("54", None)
        self.assertTrue(crawl.retry_job(self.db, jid))
        task = jobs.claim(self.db, lane="source")
        self.db.execute("INSERT INTO remote_posts(post_id,reason) VALUES ('54','deleted')")
        with patch.object(jobs, "fetch_page") as read:
            jobs.collect_page(self.db, task)
            read.assert_not_called()
        self.assertEqual(self.db.execute("SELECT state FROM jobs WHERE job_id=%s", (jid,)).fetchone()["state"],
                         "succeeded")
        self.assertEqual(crawl.enqueue(self.db, [("status","54")])["queued"], 0)

    def test_profile_check_park_and_recheck_without_overwriting_checkpoint(self):
        from worker import crawl, sources

        main = self.seed("head", handle="artist", userId="18", anchorUserId="18", error="http_500")
        extra = self.seed(
            "older",
            handle="artist",
            anchorUserId="18",
            error="http_500",
            backlog=True,
            progress="partial_scan",
            cursor="keep",
        )
        self.db.execute("UPDATE jobs SET attempts=3, run_after=now()")
        task = jobs.claim(self.db, lane="source")
        self.assertEqual(task["job_id"], main)
        with (
            patch.object(
                sources,
                "request_json",
                side_effect=[{"reason": "suspended", "code": 404, "id": "18"}, UpstreamError(404)],
            ) as wire,
            patch.object(jobs, "anchored_page") as fetch,
        ):
            with self.assertRaises(sources.SourceError) as failure:
                jobs.collect_page(self.db, task)
            jobs.handle_failure(self.db, task, failure.exception)
            self.assertEqual(wire.call_count, 2)
            fetch.assert_not_called()
        self.assertFalse(self.db.execute("SELECT FROM remote_accounts").fetchall())
        self.assertEqual(
            self.db.execute(
                "SELECT count(*) AS n FROM jobs WHERE state='paused' AND last_error_code='profile_suspected'"
            ).fetchone()["n"],
            2,
        )
        pending = crawl.dashboard(self.db, {"filter": "paused"})
        self.assertEqual([str(main)], [row["id"] for row in pending["jobs"]])
        self.assertEqual(self.request("paused")["blocked"]["review"], 1)
        self.assertTrue(crawl.retry_job(self.db, main))
        with (
            patch.object(
                sources,
                "request_json",
                return_value={"user": {"screen_name": "artist", "id": "18", "protected": False}},
            ) as wire,
            patch.object(jobs, "anchored_page", return_value=([], None, "statuses")),
        ):
            jobs.collect_page(self.db, jobs.claim(self.db, lane="source"))
            wire.assert_called_once()
        self.assertEqual(
            self.db.execute("SELECT cursor FROM source_progress WHERE scope='older:fxembed'").fetchone()[
                "cursor"
            ],
            "keep",
        )
        self.assertEqual(
            self.db.execute("SELECT state FROM jobs WHERE job_id=%s", (extra,)).fetchone()["state"], "ready"
        )
