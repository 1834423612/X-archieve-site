"""Pool leases share public jobs, never their continuations or failed-attempt counters."""

import tempfile
from unittest import TestCase
from unittest.mock import patch

from worker import jobs, pool_client, sources
from worker.crawl import enqueue
from worker.database import connect
from worker.ingest import ingest_page, queue
from worker.media import UpstreamError

AUTHOR = {"id": "9", "screen_name": "folio"}
POST = {"id": "10", "text": "public", "author": AUTHOR}
REPLY = {**POST, "id": "11", "replying_to": {"status": "10"}}
ARTICLE = {**POST, "article": {"id": "810", "title": "Test", "content": {"blocks": [
    {"text": "first"}, {"text": "second"}
]}}}


class PoolLane(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.enterContext(patch("worker.pool_client.enabled", return_value=True))
        self.enterContext(patch("worker.pool_client._headers", return_value={"Authorization": "simulated"}))
        self.transport = self.enterContext(patch("worker.sources.request_json"))

    def take(self):
        task = jobs.claim(self.db, lane="pool")
        self.assertIsNotNone(task)
        task["_poolLease"] = True
        return task

    def status(self):
        queue(self.db, "status", "pool-test", {"source": "fxembed", "id": "10", "scope": "pool-test"})
        return self.take()

    def run_lease(self, task):
        with jobs.pool_scope(task):
            if task["job_type"] == "timeline":
                jobs.process_mirror(self.db, task, pool=True)
            else:
                jobs.process(self.db, task)

    def fresh_article_sweep(self):
        self.enterContext(patch.dict("os.environ", ARCHIVE_POOL_ARTICLES="1"))
        self.db.execute("INSERT INTO targets(handle,user_id,source,state) VALUES ('folio','9','fxembed','syncing')")
        queue(self.db, "timeline", "articles", {
            "source": "fxembed", "handle": "folio", "anchorUserId": "9",
            "profileRoute": "articles", "recoveryRoute": "articles", "scope": "articles",
            "backlog": True,
        })

    def article_sweep(self):
        self.fresh_article_sweep()
        self.db.execute("""INSERT INTO source_progress(scope,state,cursor,pages)
            VALUES ('articles:fxembed','in_progress','official-only',2)""")
        self.db.execute("UPDATE jobs SET last_error_code='http_500' WHERE dedupe_key='articles'")

    def test_an_inconclusive_pool_head_yields_a_boosted_first_read(self):
        from worker.ingest import FIRST_CAPTURE

        for head in ({"results": []}, {"results": [], "partial": True}):
            with self.subTest(head=head), self.db.transaction(force_rollback=True):
                enqueue(self.db, [("handle", "folio")])
                self.transport.side_effect = [{"user": {**AUTHOR, "statuses": 7}}, head]
                self.run_lease(self.take())
                self.run_lease(self.take())
                queue(self.db, "timeline", "manual", {"handle": "manual", "source": "fxembed"}, priority=70)
                resume = jobs.claim(self.db, lane="source")
                self.assertEqual(resume["payload"]["handle"], "folio")
                self.assertEqual(resume["priority"], FIRST_CAPTURE)
                self.assertIsNone(self.db.execute("SELECT 1 FROM source_progress").fetchone())

    def test_empty_public_first_page_with_cursor_does_not_spend_first_capture(self):
        from worker.ingest import FIRST_CAPTURE

        for pool in (False, True):
            with self.subTest(pool=pool), self.db.transaction(force_rollback=True):
                enqueue(self.db, [("handle", "folio")])
                key = {"poolPage": "p1." + "z" * 65} if pool else {"cursor": {"bottom": "official"}}
                self.transport.side_effect = [
                    {"user": {**AUTHOR, "statuses": 2}}, {"results": [], **key}, {"results": [POST]},
                ]
                if pool:
                    self.run_lease(self.take())
                    self.run_lease(self.take())
                else:
                    jobs.process(self.db, jobs.claim(self.db, lane="source"))
                self.db.execute("UPDATE jobs SET run_after=now()")
                row = self.take() if pool else jobs.claim(self.db, lane="source")
                self.assertEqual(row["priority"], FIRST_CAPTURE)
                if pool:
                    self.run_lease(row)
                else:
                    jobs.process(self.db, row)
                self.assertEqual(self.db.execute("SELECT priority FROM jobs WHERE job_type='timeline'").fetchone()["priority"], 100)
                self.assertIsNotNone(self.db.execute("SELECT FROM posts WHERE post_id='10'").fetchone())
                self.assertEqual(self.db.execute("SELECT head_ids FROM targets").fetchone()["head_ids"], ["10"])

    def test_articles_can_move_to_pool_during_official_cooldown(self):
        self.article_sweep()
        self.db.execute("UPDATE jobs SET last_error_code='page_budget' WHERE dedupe_key='articles'")
        self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed',now()+interval '1 hour')")
        self.assertEqual(self.take()["dedupe_key"], "articles")

    def overlapping_listing(self, route):
        self.db.execute("INSERT INTO targets(handle,user_id,source,state) VALUES ('folio','9','fxembed','syncing')")
        queue(self.db, "timeline", "active", {
            "source": "fxembed", "handle": "folio", "anchorUserId": "9", "profileRoute": route, "scope": "active",
        })
        self.db.execute("""INSERT INTO source_progress(scope,state,cursor,pages)
                           VALUES ('active:fxembed','in_progress','official-only',8)""")

    def peer_reader(self):
        from test_source_manager import replica

        from worker import source_registry

        catalogue = source_registry.validate({"version": 1, "sources": [replica("north")]})
        self.enterContext(patch.dict("os.environ", FXEMBED_MIRROR_ENABLED="1"))
        self.enterContext(patch.object(source_registry, "installed", return_value=catalogue))
        return catalogue["north"]

    def test_only_the_cursor_issuer_can_trigger_a_peer_walk_and_media_sweep(self):
        peer = self.peer_reader()
        self.overlapping_listing("replies")
        self.db.execute("UPDATE jobs SET payload=payload||jsonb_build_object('readerIssuer',%s::text)", (peer.issuer,))
        self.db.execute("""INSERT INTO timeline_health(source,route,pagination,retry_at)
            VALUES ('official','replies',true,now()+interval '4 minutes')""")
        jobs.schedule_healthy_media(self.db)
        self.assertEqual(self.db.execute("SELECT count(*) n FROM jobs").fetchone()["n"], 1)
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.db.execute("UPDATE timeline_health SET source=%s", (peer.series,))
        # The peer's own timeline failed. The primary media route is also down,
        # but another enabled reader can still capture a separate media listing.
        with self.db.transaction(force_rollback=True):
            self.db.execute("""INSERT INTO timeline_health(source,route,pagination,retry_at)
                VALUES ('official','media',false,now()+interval '5 minutes')""")
            jobs.schedule_healthy_media(self.db)
            self.assertEqual(self.db.execute("SELECT count(*) n FROM jobs").fetchone()["n"], 2)
        self.assertEqual(self.take()["dedupe_key"], "active")

    def test_provider_cooldown_only_affects_the_peer_that_owns_the_live_token(self):
        peer = self.peer_reader()
        self.overlapping_listing("replies")
        self.db.execute("UPDATE jobs SET payload=payload||jsonb_build_object('readerIssuer',%s::text)", (peer.issuer,))
        self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed',now()+interval '4 minutes')")
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.db.execute("UPDATE provider_cooldowns SET provider=%s", (peer.provider,))
        self.assertEqual(self.take()["dedupe_key"], "active")

    def test_a_peer_history_check_needs_the_fenced_issuer_before_it_can_resume(self):
        from worker import public_recovery

        peer = self.peer_reader()
        key = self.failed_handoff(checkpoint=True)
        self.db.execute("UPDATE jobs SET payload=payload||jsonb_build_object('readerIssuer',%s::text)", (peer.issuer,))
        public_recovery.reconcile_failed_listings(self.db)
        self.assertFalse(self.db.execute("SELECT payload ? 'recheckedPool' value FROM jobs").fetchone()["value"])
        self.db.execute("""UPDATE jobs SET payload=jsonb_set(payload,'{publicHandoff,failed}',to_jsonb(%s::text))""",
                        (peer.provider,))
        public_recovery.reconcile_failed_listings(self.db)
        self.assertEqual(self.take()["job_id"], key)

    def test_replies_retirement_matches_the_reader_even_if_other_routes_are_down(self):
        from worker import public_recovery

        peer = self.peer_reader()
        self.stalled_unrequested_replies()
        self.db.execute("UPDATE jobs SET payload=payload||jsonb_build_object('readerIssuer',%s::text)", (peer.issuer,))
        public_recovery.resume_posts_only(self.db)
        self.assertEqual(self.db.execute("SELECT payload->>'profileRoute' r FROM jobs").fetchone()["r"], "replies")
        self.db.execute("UPDATE timeline_health SET source=%s WHERE pagination", (peer.series,))
        public_recovery.resume_posts_only(self.db)
        job = self.db.execute("SELECT payload FROM jobs").fetchone()["payload"]
        self.assertEqual(job["profileRoute"], "statuses")
        self.assertNotIn("readerIssuer", job)

    def test_healthy_walk_is_not_replayed_but_each_cold_listing_can_be_taken_over(self):
        for route in ("statuses", "media", "replies"):
            with self.subTest(route=route), self.db.transaction(force_rollback=True):
                self.overlapping_listing(route)
                with self.db.transaction(force_rollback=True):
                    self.db.execute("UPDATE jobs SET last_error_code='page_budget'")
                    self.assertEqual(jobs.claim(self.db, lane="pool", pool_slots=6), [])
                self.assertIsNone(jobs.claim(self.db, lane="pool"))
                self.db.execute("""INSERT INTO timeline_health(source,route,pagination,retry_at)
                    VALUES ('official',%s,false,now()+interval '1 hour')""", (route,))
                self.assertIsNone(jobs.claim(self.db, lane="pool"))
                self.db.execute("UPDATE timeline_health SET pagination=true")
                self.assertIsNone(jobs.claim(self.db, lane="source"))
                self.assertEqual(self.take()["dedupe_key"], "active")

    def test_ownerless_lease_or_stale_due_walk_can_be_rescued_without_a_global_outage(self):
        self.overlapping_listing("media")
        with self.db.transaction(force_rollback=True):
            self.db.execute("""UPDATE jobs SET state='leased',lease_until=now()-interval '5 seconds',
                               lease_owner='former'""")
            self.assertEqual(self.take()["dedupe_key"], "active")
        self.db.execute("UPDATE source_progress SET updated_at=now()-interval '30 minutes'")
        self.db.execute("UPDATE jobs SET run_after=now()+interval '1 hour'")
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.db.execute("UPDATE jobs SET run_after=now()-interval '20 minutes'")
        self.assertEqual(self.take()["dedupe_key"], "active")

    def test_overlap_yields_after_two_duplicate_pages_and_retains_both_checkpoints(self):
        for recent in (False, True):
            with self.subTest(recent=recent), self.db.transaction(force_rollback=True):
                self.verify_overlap(recent)

    def verify_overlap(self, recent):
        self.overlapping_listing("media")
        if recent:
            self.db.execute("""UPDATE jobs SET payload=payload||'{"recent":true,"anchors":["10","11"]}'""")
        ingest_page(self.db, {"posts": [{"id": str(i), "author": {"id": "9"}} for i in (10, 11)]})
        self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed',now()+interval '1 hour')")
        for i, token in [(10, "q"), (11, "n")]:
            self.transport.return_value = {"results": [{**POST, "id": str(i)}], "poolPage": "p1." + token * 66}
            self.run_lease(self.take())
        self.db.execute("DELETE FROM provider_cooldowns")
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        with self.db.transaction(force_rollback=True):
            primary = jobs.claim(self.db, lane="source")
            self.assertEqual(primary["payload"]["pool"]["next"], "p1." + "n" * 66)
            self.assertNotIn("holdUntil", primary["payload"]["pool"])
            self.assertEqual(self.db.execute("SELECT cursor FROM source_progress").fetchone()["cursor"], "official-only")
        self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed',now()+interval '1 hour')")
        self.transport.return_value = {"results": [{**POST, "id": "12"}], "poolPage":"p1."+"m"*66}
        self.run_lease(self.take())
        self.assertEqual(self.transport.call_args.args[1]["pool_page"], "p1."+"n"*66)
        saved = self.db.execute("SELECT payload->'pool' AS p FROM jobs WHERE dedupe_key='active'").fetchone()["p"]
        self.assertIn("holdUntil", saved)
        self.assertNotIn("standby", saved)
        self.assertEqual(saved["added"], 1)

    def test_pool_does_not_restart_a_progressing_official_article_scan(self):
        self.article_sweep()
        for reason in (None, "page_budget"):
            self.db.execute("UPDATE jobs SET last_error_code=%s WHERE dedupe_key='articles'", (reason,))
            self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.db.execute("UPDATE source_progress SET pages=0,cursor=NULL")
        self.db.execute("UPDATE jobs SET last_error_code=NULL WHERE dedupe_key='articles'")
        task = self.take()
        self.transport.return_value = {"results": [ARTICLE], "poolPage": "p1." + "b" * 50}
        self.run_lease(task)
        self.db.execute("UPDATE source_progress SET pages=1,cursor='independent'")
        self.assertEqual(self.take()["job_id"], task["job_id"])

    def test_articles_have_independent_tickets_and_repair_only_missing_bodies(self):
        self.article_sweep()
        ingest_page(self.db, {"posts": [
            {"id": "10", "author": {"id": "9"}, "text": "saved caption"},
            {"id": "11", "author": {"id": "9"}, "article": "saved body"},
            {"id": "15", "author": {"id": "7"}, "text": "other owner"},
        ]})
        self.db.execute("INSERT INTO exclusions(post_id) VALUES ('14')")
        ticket = "p1." + "a" * 54
        self.transport.return_value = {"results": [
            ARTICLE, ARTICLE, {**ARTICLE, "id": "11"}, {**ARTICLE, "id": "12"},
            {**ARTICLE, "id": "13", "author": {"id": "8"}}, {**ARTICLE, "id": "14"},
            {**ARTICLE, "id": "15"}, {**ARTICLE, "id": "16", "reposted_by": AUTHOR},
            {**POST, "id": "17"}, {**POST, "id": "18", "article": {"preview_text": "draft"}},
        ], "poolPage": ticket, "cursor": {"bottom": "forbidden"}}
        self.run_lease(self.take())
        self.assertEqual(self.transport.call_args.args[:2], (
            pool_client.ORIGIN + "/2/profile/id:9/articles", {"count": 20}
        ))
        saved = self.db.execute("""SELECT p.post_id, v.full_text, v.rich_text->>'article' body
            FROM posts p JOIN post_versions v ON p.selected_version_id=v.version_id ORDER BY p.post_id""").fetchall()
        self.assertEqual([(r["post_id"], r["body"]) for r in saved], [
            ("10", "first\nsecond"), ("11", "saved body"), ("12", "first\nsecond"), ("15", None)
        ])
        self.assertEqual(saved[0]["full_text"], "saved caption")
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.transport.return_value = {"results": [ARTICLE], "poolPage": "p1." + "z" * 54}
        self.run_lease(self.take())
        self.assertEqual(self.transport.call_args.args[1], {"count": 20, "pool_page": ticket})
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.assertIsNotNone(jobs.claim(self.db, lane="source"))
        self.assertEqual(self.db.execute("SELECT count(*) n FROM captured_items").fetchone()["n"], 5)
        self.assertEqual(self.db.execute("SELECT cursor FROM source_progress").fetchone()["cursor"], "official-only")

    def test_complete_empty_article_sweep_uses_two_peer_reads_and_no_anonymous_replay(self):
        self.fresh_article_sweep()
        self.db.execute("""UPDATE targets SET state='waiting',next_sync=now()+interval '30 minutes',
                            head_ids=ARRAY['555']""")
        ticket = "p1." + "s" * 54
        for tail in ({"results": []}, {"results": [], "poolPage": "p1." + "t" * 54},
                     {"results": [ARTICLE]}):
            with self.subTest(empty=not tail["results"], ticket="poolPage" in tail), self.db.transaction(force_rollback=True):
                self.transport.reset_mock()
                self.transport.side_effect = [{"results": [], "poolPage": ticket}, tail]
                self.run_lease(self.take())
                self.assertIsNone(self.db.execute("SELECT 1 FROM source_progress").fetchone())
                self.assertIsNone(jobs.claim(self.db, lane="source"))
                self.run_lease(self.take())
                self.assertEqual(self.transport.call_count, 2)
                self.assertEqual(self.transport.call_args.args[1], {"count": 20, "pool_page": ticket})
                self.assertIsNone(jobs.claim(self.db, lane="source"))
                self.assertIsNone(jobs.claim(self.db, lane="pool"))
                row = self.db.execute("""SELECT j.state, p.state AS coverage,p.pages,p.cursor,t.state AS owner,
                                           t.head_ids,t.next_sync=now()+interval '30 minutes' AS preserved
                                         FROM jobs j JOIN source_progress p ON p.scope=j.dedupe_key||':fxembed'
                                         CROSS JOIN targets t WHERE j.dedupe_key='articles'""").fetchone()
                self.assertEqual(row, {"state": "succeeded", "coverage": "endpoint_exhausted", "pages": 2,
                                       "cursor": None, "owner": "waiting", "head_ids": ["555"], "preserved": True})
                self.assertEqual(bool(self.db.execute("SELECT 1 FROM posts WHERE post_id='10'").fetchone()),
                                 bool(tail["results"]))

    def test_article_sweep_requires_an_unfiltered_chain_and_never_overwrites_another_cursor(self):
        self.fresh_article_sweep()
        ticket = "p1." + "a" * 54
        head = {"results": [], "poolPage": ticket}
        for first, tail in (
            ({**head, "partial": True}, None),
            ({**head, "cursor": {"bottom": "raw"}}, None),
            ({**head, "results": [POST]}, None),
            ({"results": []}, None),
            (head, head),
            (head, {"results": [], "partial": True}),
            (head, {"results": [POST]}),
            (head, {"results": [{**ARTICLE, "article": {"preview_text": "no body"}}]}),
        ):
            with self.subTest(first=first, tail=tail), self.db.transaction(force_rollback=True):
                self.transport.side_effect = [first, tail]
                self.run_lease(self.take())
                if tail is not None:
                    self.run_lease(self.take())
                self.assertIsNone(jobs.claim(self.db, lane="pool"))
                self.assertIsNotNone(jobs.claim(self.db, lane="source"))
                self.assertIsNone(self.db.execute("SELECT 1 FROM source_progress").fetchone())

        self.transport.side_effect = [head, {"results": []}]
        self.run_lease(self.take())
        lease = self.take()
        self.db.execute("""INSERT INTO source_progress(scope,state,cursor,pages)
                           VALUES ('articles:fxembed','in_progress','different-issuer',1)""")
        self.run_lease(lease)
        self.assertEqual(self.db.execute("SELECT cursor FROM source_progress").fetchone()["cursor"], "different-issuer")
        self.assertIsNotNone(jobs.claim(self.db, lane="source"))

    def test_article_sweep_never_certifies_a_filtered_or_conflicting_first_page(self):
        self.fresh_article_sweep()
        self.db.execute("INSERT INTO exclusions(post_id) VALUES ('15')")
        ticket = "p1." + "a" * 54
        for extra in (POST, ARTICLE, {**ARTICLE, "id": "15"}):
            with self.subTest(extra=extra), self.db.transaction(force_rollback=True):
                self.transport.side_effect = [{"results": [ARTICLE, extra], "poolPage": ticket}, {"results": []}]
                self.run_lease(self.take())
                self.run_lease(self.take())
                self.assertIsNone(self.db.execute("SELECT 1 FROM source_progress").fetchone())
                self.assertIsNotNone(jobs.claim(self.db, lane="source"))
                self.assertEqual(self.db.execute("SELECT post_id FROM posts").fetchall(), [{"post_id": "10"}])

    def test_article_pool_empty_page_hands_back_without_retry(self):
        self.article_sweep()
        self.transport.return_value = {"results": [], "poolPage": "p1." + "a" * 54}
        self.run_lease(self.take())
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.assertIsNotNone(jobs.claim(self.db, lane="source"))
        self.assertIsNone(self.db.execute("SELECT 1 FROM posts").fetchone())

    def test_article_pool_respects_feature_switch_policy_and_protection(self):
        self.article_sweep()
        with patch.dict("os.environ", ARCHIVE_POOL_ARTICLES="0"):
            self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.db.execute("""UPDATE targets SET capture_policy='{"original":false}'""")
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.db.execute("UPDATE targets SET capture_policy='{}'")
        self.db.execute("INSERT INTO protected_authors(user_id,handle) VALUES ('9','folio')")
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.db.execute("DELETE FROM protected_authors WHERE user_id='9'")
        self.transport.return_value = {"results": [ARTICLE], "poolPage": "p1." + "a" * 54}
        self.run_lease(self.take())
        with patch.dict("os.environ", ARCHIVE_POOL_ARTICLES="0"):
            self.assertIsNone(jobs.claim(self.db, lane="pool"))
            self.assertIsNotNone(jobs.claim(self.db, lane="source"))

    def test_article_pool_failure_spends_no_official_attempt_or_cursor(self):
        self.article_sweep()
        self.transport.side_effect = UpstreamError(502)
        task = self.take()
        with self.assertRaises(UpstreamError) as exc:
            self.run_lease(task)
        jobs.handle_failure(self.db, task, exc.exception)
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.assertEqual(jobs.claim(self.db, lane="source")["attempts"], 1)
        self.assertEqual(self.db.execute("SELECT cursor FROM source_progress").fetchone()["cursor"], "official-only")
        self.transport.assert_called_once()

    def test_healthy_pool_processes_public_profile_and_owned_head_once(self):
        enqueue(self.db, [("handle", "folio")])
        jobs.schedule(self.db)
        unrelated = {"id": "700", "text": "other", "author": {"id": "52", "screen_name": "someone"}}
        self.transport.side_effect = [
            {"user": AUTHOR},
            {"results": [POST, unrelated], "cursor": {"bottom": "do-not-forward"}},
        ]
        first = self.take()
        self.run_lease(first)
        second = self.take()
        self.assertEqual(first["job_id"], second["job_id"])
        self.run_lease(second)
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.assertEqual([c.args[0] for c in self.transport.call_args_list], [
            pool_client.ORIGIN + "/2/profile/folio",
            pool_client.ORIGIN + "/2/profile/id:9/statuses",
        ])
        self.assertEqual(self.db.execute("select post_id from posts").fetchall(), [{"post_id": "10"}])
        self.assertFalse(self.db.execute("select * from public_mirror_progress").fetchall())
        self.assertFalse(self.db.execute("select * from source_progress where cursor is not null").fetchall())
        next_job = jobs.claim(self.db, lane="source")
        self.assertEqual((next_job["job_id"], next_job["attempts"]), (first["job_id"], 1))
        self.assertEqual(next_job["payload"]["pool"]["added"], 1)

    def delayed_head(self, route="replies"):
        self.recent_head(route)
        if route == "statuses":
            self.db.execute("""UPDATE targets SET capture_policy='{"reply":false}'""")
        self.recent_page([10, 11], "v")
        self.db.execute("""UPDATE jobs SET updated_at=now()-interval '100 seconds',
            payload=jsonb_set(payload,'{pool,holdUntil}','1')""")

    def test_busy_pool_keeps_active_coverage_if_the_only_direct_alternative_is_a_weaker_head(self):
        for route in ("replies", "statuses"):
            with self.subTest(route=route), self.db.transaction(force_rollback=True):
                self.delayed_head(route)
                self.db.execute("""INSERT INTO timeline_health(source,route,pagination,retry_at)
                    VALUES ('official',%s,false,now()+interval '2 minutes')""", (route,))
                self.assertIsNone(jobs.claim(self.db, lane="source"))
                self.recent_page([12], "w")
                self.assertEqual(self.transport.call_args.args[1]["pool_page"], "p1." + "v"*66)
                self.assertEqual(self.db.execute("SELECT state,pages FROM source_progress").fetchone(),
                                 {"state": "recent_scan", "pages": 2})

    def test_unusable_or_unrelated_pool_walk_must_not_reserve_a_cooling_head(self):
        self.delayed_head()
        self.db.execute("""INSERT INTO timeline_health(source,route,pagination,retry_at)
            VALUES ('official','replies',false,now()+interval '2 minutes')""")
        for sql in (
            "INSERT INTO provider_cooldowns VALUES ('fxembed_pool',now()+interval '1 hour')",
            "INSERT INTO provider_cooldowns VALUES ('fxembed_pool:replies',now()+interval '1 hour')",
            "UPDATE jobs SET payload=jsonb_set(payload,'{pool,next}','\"unusable\"')",
            "UPDATE jobs SET payload=jsonb_set(payload,'{pool,uid}','\"1\"')",
            "UPDATE jobs SET payload=jsonb_set(payload,'{pool,issue}','\"network\"')",
            "UPDATE jobs SET payload=jsonb_set(payload,'{pool,standby}','true')",
            "UPDATE jobs SET payload=jsonb_set(payload,'{pool,retryAt}',to_jsonb(extract(epoch FROM now())+60))",
            "UPDATE targets SET capture_policy='{\"reply\":false}'",
            "DELETE FROM timeline_health",
        ):
            with self.subTest(sql=sql), self.db.transaction(force_rollback=True):
                self.db.execute(sql)
                self.assertIsNotNone(jobs.claim(self.db, lane="source"))

    def test_a_malformed_or_wrong_owner_ticket_cannot_keep_a_live_affinity_lock(self):
        self.delayed_head()
        self.db.execute("""UPDATE jobs SET payload=jsonb_set(payload,'{pool,holdUntil}',
                            to_jsonb(extract(epoch FROM clock_timestamp())::bigint+90))""")
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        for sql in (
            """UPDATE jobs SET payload=jsonb_set(payload,'{pool,next}','"p1.bad"')""",
            """UPDATE jobs SET payload=jsonb_set(payload,'{pool,next}',to_jsonb('p1.' || repeat('a',6001)))""",
            """UPDATE jobs SET payload=jsonb_set(payload,'{checkpointOwner}','"35"')""",
        ):
            with self.subTest(sql=sql), self.db.transaction(force_rollback=True):
                self.db.execute(sql)
                self.assertIsNone(jobs.claim(self.db, lane="pool"))
                self.assertIsNotNone(jobs.claim(self.db, lane="source"))

    def test_transient_after_claim_hands_an_open_walk_back_instead_of_superseding_it_with_media(self):
        self.delayed_head()
        job = jobs.claim(self.db, lane="source")
        self.transport.reset_mock()
        self.transport.side_effect = [UpstreamError(502), {"results": [POST]}]
        with self.assertRaises(UpstreamError) as cause, jobs.pool_scope(job, self.db):
            jobs.process(self.db, job)
        self.assertEqual(self.transport.call_count, 1)
        jobs.handle_failure(self.db, job, cause.exception)
        self.transport.side_effect = None
        self.recent_page([12], "w")
        self.assertEqual(self.transport.call_args.args[1]["pool_page"], "p1." + "v"*66)
        self.assertEqual(self.db.execute("SELECT state,pages FROM source_progress").fetchone(),
                         {"state": "recent_scan", "pages": 2})

    def test_delayed_incremental_second_page_can_finish_a_pair_behind_first_captures(self):
        self.delayed_head()
        self.db.execute("UPDATE jobs SET updated_at=now()-interval '32 seconds'")
        for handle, uid in [("old", "500"), ("new", "600")]:
            self.db.execute("INSERT INTO targets(handle,user_id,source,state) VALUES (%s,%s,'fxembed','syncing')",
                            (handle, uid))
            queue(self.db, "timeline", handle, {"handle": handle, "source": "fxembed", "scope": handle},
                  priority=jobs.FIRST_CAPTURE if handle=="new" else 100)
        self.db.execute("UPDATE jobs SET run_after=now()-interval '15 minutes' WHERE dedupe_key='old'")
        self.assertEqual(self.take()["dedupe_key"], "new")
        self.assertEqual(self.take()["dedupe_key"], "head")
        self.assertEqual(self.take()["dedupe_key"], "old")

    def test_legacy_unpaged_reply_marker_does_not_block_a_different_public_tab(self):
        self.db.execute("INSERT INTO targets(handle,user_id,source,state) VALUES ('folio','9','fxembed','syncing')")
        queue(self.db, "timeline", "history", {
            "source": "fxembed", "handle": "folio", "userId": "9", "profileRoute": "statuses",
            "scope": "history", "pool": {"uid": "9", "route": "replies", "listing": True},
        })
        self.db.execute("""INSERT INTO source_progress(scope,cursor,pages,state)
            VALUES ('history:fxembed','preserved',6,'in_progress')""")
        self.db.execute("""INSERT INTO timeline_health(source,route,pagination,retry_at)
            VALUES ('official','statuses',true,now()+interval '1 hour')""")
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.transport.return_value = {"results": [POST]}
        self.run_lease(self.take())
        self.assertNotIn("pool_page", self.transport.call_args.args[1])
        self.assertNotIn("with_replies", self.transport.call_args.args[1])
        self.assertEqual(self.transport.call_args.args[0], pool_client.ORIGIN + "/2/profile/id:9/statuses")
        self.assertEqual(self.db.execute("SELECT cursor FROM source_progress").fetchone()["cursor"], "preserved")
        self.assertIsNone(jobs.claim(self.db, lane="pool"))

    def test_old_listing_cannot_block_another_tab_or_supply_its_ticket(self):
        self.db.execute("INSERT INTO targets(handle,user_id,source,state) VALUES ('folio','9','fxembed','syncing')")
        queue(self.db, "timeline", "history", {
            "source": "fxembed", "handle": "folio", "anchorUserId": "9", "profileRoute": "media",
            "scope": "history", "backlog": True,
            "pool": {"uid":"9", "route":"replies", "paged":True, "listing":True, "pages":7, "added":3},
        })
        self.transport.return_value = {"results":[POST]}
        self.db.execute("""UPDATE jobs SET payload=jsonb_set(payload,'{pool,retryAt}',
                            to_jsonb(extract(epoch FROM now())+300))""")
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.db.execute("UPDATE jobs SET payload=payload#-'{pool,retryAt}'")
        self.run_lease(self.take())
        self.assertNotIn("pool_page", self.transport.call_args.args[1])
        self.assertEqual(self.transport.call_args.args[0], pool_client.ORIGIN+"/2/profile/id:9/media")
        current = self.db.execute("SELECT payload->'pool' p FROM jobs WHERE dedupe_key='history'").fetchone()["p"]
        self.assertEqual((current["route"],current["priorPages"],current["pages"]), ("media",7,1))
        self.assertIsNone(jobs.claim(self.db, lane="pool"))

    def test_stale_ticket_on_official_transition_is_not_retried_on_failure(self):
        self.db.execute("INSERT INTO targets(handle,user_id,source,state) VALUES ('folio','9','fxembed','syncing')")
        queue(self.db, "timeline", "history", {
            "source": "fxembed", "handle": "folio", "anchorUserId": "9", "profileRoute": "statuses",
            "scope": "history", "backlog": True,
            "pool": {"uid":"9", "route":"replies", "paged":True, "next":"p1."+"s"*60, "pages":7, "added":3},
        })
        self.transport.side_effect = UpstreamError(503)
        task = self.take()
        with self.assertRaises(UpstreamError) as error:
            self.run_lease(task)
        jobs.handle_failure(self.db, task, error.exception)
        self.assertNotIn("pool_page", self.transport.call_args.args[1])
        self.assertIsNone(jobs.claim(self.db,lane="pool"))
        self.assertNotIn("next", jobs.claim(self.db,lane="source")["payload"]["pool"])

    def test_profile_and_first_pool_listing_bound_writer_lock_round_trips(self):
        import tempfile

        from psycopg import Pipeline

        if not Pipeline.is_supported():
            self.skipTest("libpq lacks pipelines")
        enqueue(self.db, [("handle", "folio")])
        self.transport.side_effect = [
            {"user": {**AUTHOR, "statuses": 2}},
            {"results": [POST], "poolPage": "p1." + "v" * 60},
        ]
        syncs = []
        for _ in range(2):
            task = self.take()
            with tempfile.TemporaryFile() as log:
                self.db.pgconn.trace(log.fileno())
                try:
                    with self.db.pipeline():
                        self.run_lease(task)
                finally:
                    self.db.pgconn.untrace()
                log.seek(0)
                syncs.append(sum(b"\tReadyForQuery" in line or b"\tFlush" in line for line in log))
        self.assertTrue(all(n <= 5 for n in syncs), syncs)
        self.assertEqual(self.db.execute("SELECT head_ids FROM targets").fetchone()["head_ids"], ["10"])

    def test_new_batch_saves_first_listing_before_loading_every_remaining_profile(self):
        enqueue(self.db, [("handle", "folio"), ("handle", "spare"), ("handle", "other")])
        self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed',now()+interval '5 minutes')")
        first = self.take()
        self.transport.return_value = {"user": {**AUTHOR, "statuses": 2}}
        self.run_lease(first)
        next_page = self.take()
        self.assertEqual(next_page["job_id"], first["job_id"])
        self.transport.return_value = {"results": [POST], "poolPage": "p1." + "x" * 60}
        self.run_lease(next_page)
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM posts WHERE post_id='10'").fetchone())
        # Once a real page is saved, fresh accounts take the next slot.
        self.assertNotEqual(self.take()["job_id"], first["job_id"])

    def test_first_pool_head_counts_empty_tail_only_after_a_verified_result(self):
        for has_posts in (False, True):
            with self.subTest(has_posts=has_posts), self.db.transaction(force_rollback=True):
                enqueue(self.db, [("handle", "folio")])
                self.transport.side_effect = [
                    {"user": {**AUTHOR, "statuses": 100}},
                    *([{"results": [POST], "poolPage": "p1." + "a"*60}] if has_posts else []),
                    {"results": [], "poolPage": "p1." + "b"*60},
                    {"results": [], "poolPage": "p1." + "c"*60},
                    {"results": []},
                ]
                for _ in range(3 + int(has_posts)):
                    self.run_lease(self.take())
                if not has_posts:
                    self.assertIsNone(self.db.execute("SELECT 1 FROM source_progress").fetchone())
                    resume = jobs.claim(self.db, lane="source")
                    self.assertIsNotNone(resume)
                    self.assertNotEqual(resume["payload"].get("profileRoute"), "media")
                    continue
                media = self.take()
                self.assertEqual(media["payload"]["profileRoute"], "media")
                self.run_lease(media)
                self.assertEqual(self.db.execute("SELECT state FROM jobs WHERE job_id=%s",
                                                (media["job_id"],)).fetchone(), {"state": "succeeded"})
                self.assertEqual(self.db.execute("SELECT pages,cursor FROM source_progress").fetchone(),
                                 {"pages": 4, "cursor": None})

    def test_posts_only_account_starts_on_statuses_and_completes_on_the_pool(self):
        enqueue(self.db, [("handle", "folio")], policies={("handle", "folio"): {"reply": False, "scheduled": False}})
        self.transport.side_effect = [
            {"user": {**AUTHOR, "statuses": 4}},
            {"results": [POST], "poolPage": "p1." + "a"*64},
            {"results": [{**POST, "id": "9"}]},
            {"results": []},
        ]
        self.run_lease(self.take())
        self.run_lease(self.take())
        self.assertNotIn("with_replies", self.transport.call_args.args[1])
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.run_lease(self.take())
        media = self.take()
        self.assertEqual(media["payload"]["headRoute"], "statuses")
        self.assertEqual(media["payload"]["profileRoute"], "media")
        self.run_lease(media)
        self.assertEqual(self.db.execute("SELECT state,last_success IS NOT NULL ok FROM targets").fetchone(),
                         {"state": "waiting", "ok": True})
        jobs.schedule(self.db)
        self.assertEqual(self.db.execute("SELECT count(*) n FROM jobs WHERE job_type='timeline'").fetchone()["n"], 1)

    def test_requested_posts_are_complete_without_replies_even_on_direct_source(self):
        self.db.execute("""INSERT INTO targets(handle,user_id,source,state,capture_policy)
                         VALUES ('folio','9','fxembed','syncing','{"reply":false,"scheduled":false}')""")
        queue(self.db, "timeline", "posts", {
            "source": "fxembed", "handle": "folio", "anchorUserId": "9", "scope": "posts",
        })
        self.transport.side_effect = [{"results": [POST]}, {"results": []}]
        job = jobs.claim(self.db, lane="source")
        jobs.process(self.db, job)
        self.assertNotIn("with_replies", self.transport.call_args.args[1])
        self.db.execute("UPDATE jobs SET run_after=now()")
        jobs.process(self.db, jobs.claim(self.db, lane="source"))
        self.assertEqual(self.db.execute("SELECT state,last_success IS NOT NULL ok FROM targets").fetchone(),
                         {"state": "waiting", "ok": True})
        self.assertEqual(self.db.execute("SELECT state FROM source_progress").fetchone()["state"], "endpoint_exhausted")

    def stalled_unrequested_replies(self):
        self.db.execute("""INSERT INTO targets(handle,user_id,source,state,capture_policy)
                         VALUES ('folio','9','fxembed','waiting','{"scheduled":false,"reply":false}')""")
        queue(self.db, "timeline", "prior", {
            "source": "fxembed", "handle": "folio", "anchorUserId": "9", "scope": "prior",
            "backlog": True, "headRoute": "replies", "profileRoute": "replies", "deferredRoute": "replies",
            "mediaSweepQueued": True, "reportedStatuses": 11, "listedStatuses": True,
            "recent": False, "emptyPages": 1, "pageHistory": ["history"],
            "pool": {"uid": "9", "route": "replies", "listing": True, "pages": 2, "paged": True, "added": 2},
        })
        self.db.execute("""INSERT INTO source_progress(scope,state,pages,cursor,updated_at,endpoint)
                    VALUES ('prior:fxembed','in_progress',2,'never-export',now()-interval '20 minutes',
                            'fxembed-v2-profile-replies')""")
        self.db.execute("""INSERT INTO timeline_health(source,route,pagination,level,retry_at)
                            VALUES ('official','replies',true,3,now()+interval '3 minutes'),
                                   ('official','statuses',false,3,now()+interval '3 minutes')""")
        return self.db.execute("SELECT job_id FROM jobs WHERE dedupe_key='prior'").fetchone()["job_id"]

    def test_legacy_failed_posts_page_is_repaired_in_place_only_once(self):
        from worker.database import ROOT

        jid = self.stalled_unrequested_replies()
        jobs.schedule(self.db)
        self.db.execute("""UPDATE jobs SET payload=payload||'{
            "pool":{"uid":"9","route":"statuses","paged":true,"listing":true,
                    "priorPages":2,"pages":1,"added":1}
        }', last_error_code='http_500',
        run_after=now()-interval '1 minute' WHERE job_id=%s""", (jid,))
        self.db.execute("""UPDATE jobs SET payload=payload||jsonb_build_object('publicHandoff',
            jsonb_build_object('job',job_id,'lease',lease_token,'failed','fxembed','error','http_500'))
            WHERE job_id=%s""", (jid,))
        self.db.execute("""INSERT INTO queue_job_sources(job_id,source,requests,failed,limited,saved_pages,
            added,last_at,last_route,last_status,last_ok)
            VALUES (%s,'pool',6,2,0,3,1,now()-interval '12 minutes','statuses',200,false)""", (jid,))
        repair = (ROOT / "db/089_repost_listing.sql").read_text()
        for change in (
            "UPDATE targets SET user_id='88'",
            "UPDATE targets SET state='disabled'",
            "UPDATE jobs SET state='paused',last_error_code='manual_pause'",
            """UPDATE jobs SET payload=payload||'{"publicReview":{}}'::jsonb""",
            """UPDATE jobs SET payload=jsonb_set(payload,'{pool,next}','"p1.live"')""",
            "UPDATE queue_job_sources SET last_status=403",
            "UPDATE queue_job_sources SET last_ok=true",
            "UPDATE queue_job_sources SET last_route='replies'",
            "INSERT INTO source_progress(scope,state) VALUES ('prior:posts:fxembed','in_progress')",
        ):
            with self.subTest(change=change), self.db.transaction(force_rollback=True):
                self.db.execute(change)
                self.assertEqual(self.db.execute(repair).rowcount, 0)
        with self.db.transaction(force_rollback=True):
            self.db.execute("UPDATE queue_job_sources SET last_at=now()")
            self.assertEqual(self.db.execute(repair).rowcount, 1)
            self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.assertEqual(self.db.execute(repair).rowcount, 1)
        self.assertEqual(self.db.execute(repair).rowcount, 0)
        task = self.take()
        self.assertEqual(task["job_id"], jid)
        self.assertEqual(task["payload"]["pool"]["priorPages"], 3)
        self.assertEqual(task["payload"]["pool"]["added"], 1)
        self.transport.side_effect = [{"results": [POST], "poolPage": "p1." + "f"*65},
                                      {"results": [{**POST, "id": "9"}]}]
        self.run_lease(task)
        self.assertNotIn("pool_page", self.transport.call_args.args[1])
        self.run_lease(self.take())
        jobs.schedule(self.db)
        self.assertEqual(self.db.execute("SELECT job_id,state FROM jobs WHERE job_type='timeline'").fetchall(),
                         [{"job_id": jid, "state": "succeeded"}])
        self.assertEqual(self.db.execute("SELECT cursor FROM source_progress WHERE scope='prior:fxembed'")
                         .fetchone()["cursor"], "never-export")

    def test_only_posts_can_leave_an_outage_once_without_consuming_the_replies_cursor(self):
        jid = self.stalled_unrequested_replies()
        jobs.schedule(self.db)
        jobs.schedule(self.db)
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        task = self.take()
        self.assertEqual(task["job_id"], jid)
        self.assertEqual(task["payload"]["profileRoute"], "statuses")
        self.assertNotIn("pageHistory", task["payload"])
        self.transport.side_effect = [{"results": [POST], "poolPage": "p1." + "f"*65},
                                      {"results": [{**POST, "id": "9"}]}]
        self.run_lease(task)
        self.assertNotIn("with_replies", self.transport.call_args.args[1])
        self.assertNotIn("pool_page", self.transport.call_args.args[1])
        self.run_lease(self.take())
        self.assertIn("pool_page", self.transport.call_args.args[1])
        self.db.execute("UPDATE targets SET next_sync=now()-interval '2 days'")
        jobs.schedule(self.db)
        self.assertEqual(self.db.execute("SELECT job_id,state FROM jobs WHERE job_type='timeline'").fetchall(),
                         [{"job_id": jid, "state": "succeeded"}])
        self.assertEqual(self.db.execute("SELECT state,last_success IS NOT NULL ok FROM targets").fetchone(),
                         {"state": "waiting", "ok": True})
        self.assertEqual(self.db.execute("SELECT cursor,pages FROM source_progress WHERE scope='prior:fxembed'")
                         .fetchone(), {"cursor": "never-export", "pages": 2})
        self.assertEqual(self.db.execute("SELECT pages,state FROM source_progress WHERE scope<>'prior:fxembed'")
                         .fetchone(), {"pages": 2, "state": "endpoint_exhausted"})

    def test_direct_source_can_finish_the_post_scope_without_reusing_an_old_cursor(self):
        jid = self.stalled_unrequested_replies()
        jobs.schedule(self.db)
        self.db.execute("DELETE FROM timeline_health")
        task = jobs.claim(self.db, lane="source")
        self.assertEqual(task["job_id"], jid)
        self.transport.return_value = {"results": [POST]}
        jobs.process(self.db, task)
        self.assertNotIn("with_replies", self.transport.call_args.args[1])
        self.assertIsNone(self.transport.call_args.args[1].get("cursor"))
        self.assertEqual(self.db.execute("SELECT state,last_success IS NOT NULL ok FROM targets").fetchone(),
                         {"state": "waiting", "ok": True})
        self.assertEqual(self.db.execute("SELECT cursor FROM source_progress WHERE scope='prior:fxembed'")
                         .fetchone()["cursor"], "never-export")

    def test_keep_a_requested_or_unsafe_old_listing_in_place(self):
        self.stalled_unrequested_replies()
        for change in (
            "UPDATE targets SET capture_policy='{}'",
            """UPDATE targets SET capture_policy='{"reply":false,"original":false,"repost":false}'""",
            "UPDATE targets SET user_id='88'",
            "UPDATE targets SET state='disabled'",
            "UPDATE jobs SET state='paused',last_error_code='manual_pause'",
            """UPDATE jobs SET payload=payload||'{"publicReview":{}}'::jsonb""",
            """UPDATE jobs SET payload=payload||'{"privateUid":"9"}'::jsonb""",
            """UPDATE jobs SET payload=jsonb_set(payload,'{pool,next}','"token"')""",
            "UPDATE source_progress SET updated_at=now()",
            "DELETE FROM timeline_health",
            ("INSERT INTO provider_cooldowns VALUES ('fxembed_pool',now()+interval '5 minutes'); "
             "INSERT INTO public_target_holds VALUES ('fxembed_pool','uid:9',now()+interval '5 minutes')"),
        ):
            with self.subTest(change=change), self.db.transaction(force_rollback=True):
                self.db.execute(change)
                jobs.schedule(self.db)
                self.assertEqual(self.db.execute("SELECT payload->>'scope' AS scope FROM jobs WHERE dedupe_key='prior'")
                                 .fetchone()["scope"], "prior")

    def independent_listing(self, route="media"):
        self.db.execute("""INSERT INTO targets(handle,user_id,source,state,capture_policy)
                         VALUES ('folio','9','fxembed','waiting','{"scheduled":false}')""")
        queue(self.db, "timeline", "side", {
            "source": "fxembed", "handle": "folio", "anchorUserId": "9", "scope": "side",
            "profileRoute": route, "recoveryRoute": route, "backlog": True,
        }, priority=120)

    def stalled_listing(self, route="statuses", *, legacy=False):
        from psycopg.types.json import Jsonb

        self.independent_listing(route)
        self.db.execute("""INSERT INTO source_progress(scope,state,cursor,pages,provider,mode,target,endpoint,updated_at)
            VALUES ('side:fxembed','in_progress','only-on-issuer',3,'fxembed','timeline','folio',%s,
                    now()-interval '1 hour')""", ("fxembed-v2-profile-" + route,))
        self.db.execute("""INSERT INTO timeline_health(source,route,pagination,level,retry_at)
            VALUES ('official',%s,true,3,now()+interval '3 minutes')""", (route,))
        evidence = {"pageHistory": [jobs.digest(["10", "11"])]}
        if legacy:
            evidence["pool"] = {"uid": "9", "route": route, "pages": 3, "added": 1, "listing": True, "paged": True}
            self.db.execute("""INSERT INTO queue_job_sources(job_id,source,requests,failed,limited,saved_pages,
                        added,last_at,last_route,last_status,last_ok)
                SELECT job_id,'pool',3,0,0,3,1,now()-interval '30 minutes',%s,200,true FROM jobs""", (route,))
        self.db.execute("UPDATE jobs SET payload=payload||%s, attempts=2,last_error_code='http_500'", (Jsonb(evidence),))

    def test_identity_commit_reopens_one_compatible_lane_even_after_quiet_polls(self):
        from contextlib import contextmanager, nullcontext
        from threading import Event

        from worker import queue_wakeup, source_registry

        @contextmanager
        def lost_after_write():
            with self.db.transaction():
                yield
                raise jobs.LostLease()

        for mode in ("same", "split", "disabled", "lost"):
            settings = source_registry.validate({"version": 1, "sources": [
                {"id": "pool", "operations": ["profile", "replies"] if mode == "same" else ["profile"]},
                {"id": "official", "enabled": mode != "disabled"},
            ]})
            with (self.subTest(mode=mode), self.db.transaction(force_rollback=True),
                  patch.object(source_registry, "installed", return_value=settings),
                  patch.object(jobs, "connect", return_value=nullcontext(self.db)),
                  patch.object(jobs, "_page_pipeline", return_value=lost_after_write() if mode == "lost" else nullcontext()),
                  patch.object(jobs.queue_metrics, "track", return_value=nullcontext()),
                  patch.object(jobs, "pool_workers", return_value=1),
                  patch.object(jobs, "_pool_idle_until", 0),
                  patch.object(jobs, "monotonic", return_value=400.0),
                  patch.object(queue_wakeup, "_deadlines", {}),
                  patch.object(queue_wakeup, "monotonic", return_value=400.0)):
                enqueue(self.db, [("handle", "folio")])
                jobs.schedule(self.db)
                lease = self.take()
                stop = Event()
                self.assertIsNone(jobs._take_pool_job(stop))
                generation = queue_wakeup.generation()
                self.transport.reset_mock()
                self.transport.return_value = {"user": {**AUTHOR, "statuses": 2}}
                with patch.object(jobs, "_take_job", return_value=(lease, None)):
                    jobs.tick(lane="pool", stopped=stop)
                self.transport.assert_called_once()
                self.assertEqual(queue_wakeup.generation(), generation)
                with patch.object(jobs, "claim", wraps=jobs.claim) as scan:
                    owned = jobs._take_pool_job(stop)
                    self.assertEqual(scan.call_count, int(mode == "same"))
                    self.assertEqual(owned is not None, mode == "same")
                self.assertEqual(queue_wakeup.wait(generation, stop, 0, lane="source"), mode == "split")
                self.assertFalse(queue_wakeup.wait(generation, stop, 0, lane="source"))
                if mode == "split":
                    owned = jobs.claim(self.db, lane="source")
                if mode in ("same", "split"):
                    self.assertEqual(owned["job_id"], lease["job_id"])
                    self.assertEqual(self.db.execute("SELECT user_id FROM targets").fetchone()["user_id"], "9")

    def test_commit_reopens_an_idle_pool_for_the_next_page_without_dropping_pacing(self):
        from contextlib import contextmanager, nullcontext
        from threading import Event

        from worker import queue_wakeup

        @contextmanager
        def lost_after_write():
            with self.db.transaction():
                yield
                raise jobs.LostLease()

        self.independent_listing("statuses")
        for mode in ("more", "budget", "terminal", "lost"):
            with (self.subTest(mode=mode), self.db.transaction(force_rollback=True),
                  patch.object(jobs, "connect", return_value=nullcontext(self.db)),
                  patch.object(jobs, "_page_pipeline", return_value=lost_after_write() if mode == "lost" else nullcontext()),
                  patch.object(jobs.queue_metrics, "track", return_value=nullcontext()),
                  patch.object(jobs, "monotonic", return_value=400.0),
                  patch.object(jobs, "pool_workers", return_value=1),
                  patch.object(jobs, "_pool_idle_until", 0),
                  patch.dict("os.environ", ARCHIVE_PAGES_PER_RUN="1" if mode == "budget" else "25")):
                lease = self.take()
                stopped = Event()
                self.assertIsNone(jobs._take_pool_job(stopped))
                self.transport.return_value = {"results": [POST]}
                if mode != "terminal":
                    self.transport.return_value["poolPage"] = "p1." + "b" * 65
                generation = queue_wakeup.generation()
                with patch.object(jobs, "_take_job", return_value=(lease, None)):
                    jobs.tick(lane="pool", stopped=stopped)
                self.assertEqual(queue_wakeup.generation(), generation)
                with patch.object(jobs, "claim", wraps=jobs.claim) as next_scan:
                    continuation = jobs._take_pool_job(stopped)
                    expected = mode in ("more", "budget")
                    self.assertEqual(next_scan.call_count, int(expected))
                    self.assertEqual(continuation is not None, expected)

    def test_pool_can_certify_overlapping_stalled_history_without_swapping_cursors(self):
        for route in ("statuses", "media"):
            with self.subTest(route=route), self.db.transaction(force_rollback=True):
                self.stalled_listing(route)
                self.recent_page([10, 11], "a")
                self.assertNotIn("cursor", self.transport.call_args.args[1])
                self.assertIsNone(jobs.claim(self.db, lane="source"))
                self.transport.return_value = {"results": [{**POST, "id": "8"}]}
                self.run_lease(self.take())
                self.assertEqual(self.transport.call_args.args[1]["pool_page"], "p1." + "a" * 66)
                self.assertEqual(self.db.execute("""SELECT j.state,p.state proof,p.cursor,p.pages,t.last_success
                    FROM jobs j CROSS JOIN source_progress p CROSS JOIN targets t WHERE j.dedupe_key='side'""").fetchone(),
                    {"state": "succeeded", "proof": "endpoint_exhausted", "cursor": "only-on-issuer",
                     "pages": 3, "last_success": None})
                self.assertEqual(self.db.execute("SELECT count(*) n FROM posts").fetchone()["n"], 3)
                self.db.execute("DELETE FROM timeline_health")
                self.assertIsNone(jobs.claim(self.db, lane="source"))
                self.assertIsNone(jobs.claim(self.db, lane="pool"))

    def test_shifted_public_pages_require_both_exact_archived_boundary_events(self):
        for issue in (None, "wrong_item", "ambiguous", "moved", "partial", "one_end", "different_owner"):
            with self.subTest(issue=issue), self.db.transaction(force_rollback=True):
                self.stalled_listing()
                # A new post shifted the page boundary since the issuer's
                # [10,11]. Only the two original events identify its range.
                ingest_page(self.db, {"posts": [
                    {**POST, "createdAt": "2024-05-01T00:00:00Z"},
                    {**POST, "id": "11", "createdAt": "2024-05-02T00:00:00Z"},
                ]})
                self.db.execute("""UPDATE source_progress SET observed_from='2024-05-01T00:00Z',
                                   observed_until='2024-05-02T00:00Z'""")
                if issue in ("ambiguous", "different_owner"):
                    ingest_page(self.db, {"posts": [
                        {**POST, "id": "29", "author": AUTHOR if issue == "ambiguous" else {"id": "30"},
                         "createdAt": "2024-05-01T00:00:00Z"},
                    ]})
                self.recent_page([14, 11], "d", **({"partial": True} if issue == "partial" else {}))
                if issue == "moved":
                    self.db.execute("""UPDATE jobs SET payload=payload||'{"pageHistory":["moved"]}'::jsonb""")
                self.transport.return_value = {"results": [
                    {**POST, "id": "8"},
                    {**POST, "id": "21" if issue == "wrong_item" else "10", "created_timestamp": 1714521600},
                ]}
                if issue == "one_end":
                    self.transport.return_value["results"].pop()
                self.run_lease(self.take())
                result = self.db.execute("""SELECT j.state,p.cursor FROM jobs j CROSS JOIN source_progress p
                    WHERE j.dedupe_key='side'""").fetchone()
                self.assertEqual(result["cursor"], "only-on-issuer")
                self.assertEqual(result["state"], "succeeded" if issue in (None, "different_owner") else "ready")

    def test_history_without_proof_never_closes_or_restarts_on_the_same_outage(self):
        for issue in ("missing", "partial", "replayed", "endpoint", "moved", "empty", "ticket"):
            with self.subTest(issue=issue), self.db.transaction(force_rollback=True):
                self.stalled_listing()
                self.recent_page([12] if issue == "missing" else [10, 11], "q",
                                 **({"partial": True} if issue == "partial" else {}))
                if issue == "endpoint":
                    self.db.execute("UPDATE source_progress SET endpoint='fxembed-v2-profile-replies'")
                if issue == "moved":
                    self.db.execute("UPDATE jobs SET payload=payload||'{\"pageHistory\":[\"another\"]}'")
                if issue == "empty":
                    self.db.execute("UPDATE jobs SET payload=payload-'pageHistory'")
                self.transport.return_value = {"results": [{**POST, "id": "8"}]}
                if issue == "replayed":
                    self.transport.return_value = {"results": [POST, {**POST, "id": "11"}]}
                elif issue == "ticket":
                    self.transport.return_value["poolPage"] = "p1." + "q" * 66
                self.run_lease(self.take())
                self.assertEqual(self.db.execute("""SELECT j.state,p.state proof,p.cursor,p.pages
                    FROM jobs j CROSS JOIN source_progress p WHERE j.dedupe_key='side'""").fetchone(),
                    {"state": "ready", "proof": "in_progress", "cursor": "only-on-issuer", "pages": 3})
                self.db.execute("""INSERT INTO queue_job_sources(job_id,source,requests,failed,limited,saved_pages,
                        added,last_at,last_route,last_status,last_ok)
                    SELECT job_id,'pool',2,0,0,2,0,now()-interval '30 minutes','statuses',200,true
                    FROM jobs WHERE dedupe_key='side'""")
                jobs.schedule(self.db)
                self.assertIsNone(jobs.claim(self.db, lane="pool"))

    def failed_handoff(self, *, checkpoint=False, mixed=False, expired=False):
        from psycopg.types.json import Jsonb

        route = "replies" if checkpoint else "statuses"
        self.independent_listing(route)
        jid = self.db.execute("SELECT job_id FROM jobs WHERE dedupe_key='side'").fetchone()["job_id"]
        error = "ReadTimeoutError" if expired else "http_500"
        pool = {"uid": "9", "route": route, "pages": 2, "paged": True, "listing": True, "added": 1}
        change = {"pool": pool, "publicHandoff": {"job": jid, "lease": 8, "failed": "fxembed", "error": error}}
        if mixed:
            pool.update(outcome="interrupted", issue="pool_mixed")
        if expired:
            change["publicReview"] = {"job": jid, "attempt": 3, "until": 1,
                                      "tried": ["fxembed"], "denied": ["fxembed"]}
        if checkpoint:
            pool["outcome"] = "known"
            change.update(userId="9", headRoute=route, listedStatuses=True, recent=False,
                          pageHistory=[jobs.digest(["10", "11"])], sweepsQueued=True)
            self.db.execute("""INSERT INTO source_progress(scope,state,cursor,pages,provider,mode,target,endpoint)
                VALUES ('side:fxembed','partial_scan','issuer-only',11,'fxembed','timeline','folio',
                        'fxembed-v2-profile-replies')""")
        self.db.execute("""UPDATE jobs SET payload=(payload-%s::text)||%s,attempts=6,max_attempts=12,
                           lease_token=8,last_error_code=%s,run_after=now()+interval '4 hours'
                           WHERE job_id=%s""", ("recoveryRoute" if checkpoint else "unused", Jsonb(change), error, jid))
        self.db.execute("""INSERT INTO queue_job_sources(job_id,source,requests,failed,limited,saved_pages,
                         added,last_at,last_route,last_status,last_ok)
                VALUES (%s,'pool',3,%s,0,2,1,now()-interval '30 minutes',%s,200,%s)""",
                        (jid, int(mixed), route, not mixed))
        return jid

    def test_verification_wont_walk_more_than_its_allowance(self):
        from worker import pool_transfer

        snapshot = {"verifyLimit": 4}
        for n in range(4):
            snapshot = pool_transfer.advance(
                snapshot, "9", "replies", [{"id": str(n+1)}], "p1."+str(n)*66, 0, 25,
            )
        self.assertNotIn("next", snapshot)
        self.assertEqual(snapshot.get("outcome"), "inconclusive")

    def test_terminal_peer_without_old_continuity_can_reprove_once_against_a_stalled_issuer(self):
        for case in ("verified", "failed", "cooldown", "admission", "wrong_scope", "busy", "giant", "disabled",
                     "retried", "legacy", "uncorroborated", "empty", "changed", "no_overlap"):
            with self.subTest(case=case), self.db.transaction(force_rollback=True):
                jid = self.failed_handoff(checkpoint=True)
                self.db.execute("""UPDATE jobs SET payload=payload||'{"coverageCheck":"media_only",
                    "pool":{"uid":"9","route":"replies","pages":42,"outcome":"end","listing":true,
                            "paged":true,"added":511}}'""")
                self.db.execute("""UPDATE queue_job_sources SET requests=42, saved_pages=42, measured_pages=42,
                                      added=511, empty_pages=1,duplicate_posts=321""")
                self.db.execute("""INSERT INTO queue_job_sources(job_id,source,requests,failed,limited,saved_pages,
                                      added,last_at,last_route,last_status,last_ok)
                             VALUES (%s,'official',45,9,0,0,0,now(),'replies',500,false)""", (jid,))
                changes = {
                    "failed": "UPDATE queue_job_sources SET failed=1 WHERE source='pool'",
                    "cooldown": "INSERT INTO provider_cooldowns VALUES ('fxembed_pool',now()+interval '1 hour')",
                    "admission": "UPDATE jobs SET attempts=1",
                    "wrong_scope": "UPDATE jobs SET payload=payload||'{\"privateUid\":\"9\"}'",
                    "busy": "UPDATE jobs SET payload=payload-'backlog'",
                    "giant": "UPDATE jobs SET payload=jsonb_set(payload,'{pool,pages}','400')",
                    "disabled": "UPDATE targets SET state='disabled'",
                    "retried": "UPDATE jobs SET payload=payload||'{\"recheckedPool\":true}'",
                    "legacy": "UPDATE jobs SET payload=payload-'coverageCheck'",
                    "uncorroborated": "DELETE FROM queue_job_sources WHERE source='official'",
                    "empty": "UPDATE queue_job_sources SET added=0 WHERE source='pool'",
                    "changed": "UPDATE jobs SET lease_token=9",
                }
                if case in changes:
                    self.db.execute(changes[case])
                jobs.schedule(self.db)
                task = jobs.claim(self.db, lane="pool")
                if case in changes:
                    self.assertIsNone(task)
                    continue
                self.assertTrue(task and task["payload"].get("recheckedPool"))
                self.assertEqual(task["payload"]["pool"]["priorPages"], 42)
                task["_poolLease"] = True
                self.transport.return_value = {"results": [POST, {**POST, "id": "11" if case == "verified" else "21"}],
                                               "poolPage": "p1." + "b"*66}
                self.run_lease(task)
                self.transport.return_value = {"results": [{**POST, "id": "3"}]}
                self.run_lease(self.take())
                jobs.schedule(self.db)
                self.assertIsNone(jobs.claim(self.db, lane="pool"))
                result = self.db.execute("""SELECT j.state,p.cursor,p.pages FROM jobs j JOIN source_progress p
                    ON p.scope='side:fxembed' WHERE j.job_id=%s""", (jid,)).fetchone()
                self.assertEqual(result, {"state": "succeeded" if case == "verified" else "ready",
                                          "cursor": "issuer-only", "pages": 11})

    def test_stalled_history_handoff_does_not_need_a_provider_wide_outage(self):
        for case in ("legacy", "expired", "mixed", "partial"):
            with self.subTest(case=case), self.db.transaction(force_rollback=True):
                jid = self.failed_handoff(checkpoint=case == "partial", mixed=case == "mixed", expired=case == "expired")
                before = self.db.execute("SELECT run_after FROM jobs WHERE job_id=%s", (jid,)).fetchone()
                jobs.schedule(self.db)
                self.assertIsNone(jobs.claim(self.db, lane="source"))
                task = self.take()
                self.assertEqual((task["job_id"], task["attempts"], task["run_after"]), (jid, 6, before["run_after"]))
                self.assertEqual(task["payload"]["pool"], {"uid": "9", "route": task["payload"]["profileRoute"],
                                                          "priorPages": 2, "added": 1})
                self.assertNotIn("publicReview", task["payload"])
                self.transport.return_value = {"results": [POST, {**POST, "id": "11"}], "poolPage": "p1." + "a" * 66}
                self.run_lease(task)
                self.assertNotIn("cursor", self.transport.call_args.args[1])
                self.transport.return_value = {"results": [{**POST, "id": "8"}]}
                self.run_lease(self.take())
                saved = self.db.execute("""SELECT j.state,p.state proof,p.cursor,p.pages FROM jobs j
                    JOIN source_progress p ON p.scope='side:fxembed' WHERE j.job_id=%s""", (jid,)).fetchone()
                self.assertEqual(saved, {"state": "succeeded", "proof": "endpoint_exhausted",
                                         "cursor": "issuer-only" if case == "partial" else None,
                                         "pages": 11 if case == "partial" else 2})

    def test_handoff_never_reopens_a_hold_changed_target_or_unproven_history(self):
        self.failed_handoff(expired=True)
        for change in (
            "UPDATE targets SET state='disabled'",
            "UPDATE targets SET user_id='22'",
            "UPDATE jobs SET lease_token=9",
            "UPDATE jobs SET state='paused',last_error_code='manual_pause'",
            "UPDATE jobs SET payload=jsonb_set(payload,'{publicReview,until}','4000000000')",
            "UPDATE jobs SET payload=jsonb_set(payload,'{publicReview,denied}','[\"fxembed_pool\"]')",
            "UPDATE jobs SET payload=payload||'{\"privateUid\":\"9\"}'",
            "UPDATE jobs SET payload=payload||'{\"sourceRefused\":true}'",
            "UPDATE jobs SET payload=payload||'{\"recheckedPool\":true}'",
            "UPDATE jobs SET payload=jsonb_set(payload,'{pool,outcome}','\"replayed\"')",
            "UPDATE jobs SET payload=jsonb_set(payload,'{pool,uid}','\"7\"')",
            "UPDATE jobs SET payload=jsonb_set(payload,'{pool,next}','\"opaque\"')",
            "UPDATE jobs SET payload=jsonb_set(payload,'{pool,issue}','\"timeline_owner_mismatch\"')",
            "UPDATE jobs SET payload=jsonb_set(payload,'{pool,retryAt}','4000000000')",
            "UPDATE jobs SET payload=jsonb_set(payload,'{pool,added}','\"bad\"')",
            "UPDATE jobs SET payload=jsonb_set(payload,'{publicHandoff,failed}','null')",
            "UPDATE queue_job_sources SET last_status=403",
            "UPDATE queue_job_sources SET last_route='media'",
            "UPDATE queue_job_sources SET last_at=now()",
            "INSERT INTO provider_cooldowns VALUES ('fxembed_pool:statuses',now()+interval '1 hour')",
        ):
            with self.subTest(change=change), self.db.transaction(force_rollback=True):
                self.db.execute(change)
                jobs.schedule(self.db)
                self.assertTrue(self.db.execute("SELECT payload->'pool' ? 'listing' AS kept FROM jobs "
                                                "WHERE dedupe_key='side'").fetchone()["kept"])

    def test_partial_checkpoint_stays_open_without_overlap_even_after_a_new_public_walk(self):
        self.failed_handoff(checkpoint=True)
        jobs.schedule(self.db)
        self.recent_page([34, 35], "b")
        self.transport.return_value = {"results": [{**POST, "id": "33"}]}
        self.run_lease(self.take())
        jobs.schedule(self.db)
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.assertEqual(self.db.execute("""SELECT j.state,p.state proof,p.cursor,p.pages,j.attempts
            FROM jobs j CROSS JOIN source_progress p WHERE j.dedupe_key='side'""").fetchone(),
            {"state": "ready", "proof": "partial_scan", "cursor": "issuer-only", "pages": 11, "attempts": 6})

    def test_newer_completed_same_sweep_retires_only_a_matching_empty_failure(self):
        jid = self.failed_handoff()
        self.db.execute("UPDATE jobs SET state='dead_letter',attempts=12,created_at=now()-interval '1 day'")
        self.db.execute("DELETE FROM queue_job_sources")
        queue(self.db, "timeline", "newer", {
            "source": "fxembed", "handle": "folio", "anchorUserId": "9", "scope": "newer",
            "profileRoute": "statuses", "recoveryRoute": "statuses", "backlog": True,
        })
        other = self.db.execute("UPDATE jobs SET state='succeeded' WHERE dedupe_key='newer' RETURNING job_id").fetchone()
        self.db.execute("""INSERT INTO source_progress(scope,state,cursor,pages,provider,mode,target,endpoint)
              VALUES ('newer:fxembed','endpoint_exhausted',NULL,8,'fxembed','timeline','folio',
                      'fxembed-v2-profile-statuses')""")
        for change in (
            "UPDATE source_progress SET state='posts_only'",
            "UPDATE source_progress SET endpoint='fxembed-v2-profile-replies'",
            "UPDATE source_progress SET target='other'",
            "UPDATE source_progress SET cursor='more'",
            "UPDATE jobs SET payload=payload||'{\"anchorUserId\":\"77\"}' WHERE dedupe_key='newer'",
            "UPDATE jobs SET payload=payload||'{\"privateUid\":\"9\"}' WHERE dedupe_key='newer'",
            "UPDATE jobs SET payload=payload-'recoveryRoute' WHERE dedupe_key='newer'",
            "UPDATE jobs SET state='paused',last_error_code='manual_pause' WHERE dedupe_key='side'",
            "INSERT INTO source_progress(scope,cursor,pages,state) VALUES ('side:fxembed','resume',2,'in_progress')",
        ):
            with self.subTest(change=change), self.db.transaction(force_rollback=True):
                self.db.execute(change)
                jobs.schedule(self.db)
                self.assertIsNone(self.db.execute("SELECT payload->'mergedInto' m FROM jobs WHERE job_id=%s",
                                                  (jid,)).fetchone()["m"])
        jobs.schedule(self.db)
        self.assertEqual(self.db.execute("""SELECT state,last_error_code,attempts,payload->'mergedInto' m
                                          FROM jobs WHERE job_id=%s""", (jid,)).fetchone(),
                         {"state": "paused", "last_error_code": "merged_sweep", "attempts": 12, "m": other["job_id"]})
        self.assertIsNone(jobs.claim(self.db, lane="pool"))

    def test_empty_reply_checkpoint_requires_scheduled_coverage_and_both_completed_alternatives(self):
        jid = self.failed_handoff(checkpoint=True)
        self.db.execute("""UPDATE targets SET head_ids=ARRAY['10'],capture_policy='{}',
            next_sync=now()+interval '1 hour',last_success=now()-interval '1 hour'""")
        self.db.execute("""UPDATE jobs SET payload=(payload-'pageHistory')||'{
            "anchors":[],"emptyPages":1,"awaitingHead":true,"listingHeads":{"media":["10"]},
            "pool":{"uid":"9","route":"replies","listing":true,"outcome":"replayed","paged":true,"added":0,"pages":2}
        }'""")
        self.db.execute("UPDATE source_progress SET pages=1")
        self.db.execute("""UPDATE queue_job_sources SET requests=2,measured_pages=2,empty_pages=2,
                           added=0,last_at=now()""")
        for route in ("statuses", "media"):
            key = "side:sweep:" + route
            queue(self.db, "timeline", key, {
                "source": "fxembed", "handle": "folio", "anchorUserId": "9", "scope": key,
                "profileRoute": route, "recoveryRoute": route, "backlog": True,
            })
            self.db.execute("UPDATE jobs SET state='succeeded' WHERE dedupe_key=%s", (key,))
            self.db.execute("""INSERT INTO source_progress(scope,state,pages,provider,mode,target,endpoint)
                VALUES (%s,'endpoint_exhausted',2,'fxembed','timeline','folio',%s)""",
                (key + ":fxembed", "fxembed-v2-profile-" + route))
        for change in (
            "UPDATE targets SET last_success=NULL",
            """UPDATE targets SET capture_policy='{"scheduled":false}'""",
            "UPDATE targets SET state='disabled'",
            "UPDATE targets SET head_ids=ARRAY['12']",
            "UPDATE queue_job_sources SET empty_pages=1,duplicate_posts=1",
            "UPDATE jobs SET last_error_code='manual_pause' WHERE job_id=" + str(jid),
            "UPDATE jobs SET lease_token=9 WHERE dedupe_key='side'",
            """UPDATE jobs SET payload=payload||'{"publicReview":{}}' WHERE dedupe_key='side'""",
            "UPDATE source_progress SET observed_from=now() WHERE scope='side:fxembed'",
            "UPDATE jobs SET state='ready' WHERE dedupe_key='side:sweep:media'",
            "UPDATE source_progress SET cursor='more' WHERE scope='side:sweep:statuses:fxembed'",
            """UPDATE jobs SET payload=payload||'{"anchorUserId":"99"}' WHERE dedupe_key='side:sweep:statuses'""",
            "INSERT INTO protected_authors(user_id,handle) VALUES ('9','folio')",
        ):
            with self.subTest(change=change), self.db.transaction(force_rollback=True):
                self.db.execute(change)
                self.assertEqual(jobs.public_recovery.reconcile_failed_listings(self.db).rowcount, 0)
        self.assertEqual(jobs.public_recovery.reconcile_failed_listings(self.db).rowcount, 1)
        self.assertEqual(jobs.public_recovery.reconcile_failed_listings(self.db).rowcount, 0)
        self.assertEqual(self.db.execute("""SELECT j.state,j.last_error_code,p.state AS coverage,p.pages,p.cursor,
            j.payload->'coverageReview'->>'outcome' AS opinion,
            t.next_sync=now()+interval '1 hour' AND t.last_success=now()-interval '1 hour' AS preserved
            FROM jobs j CROSS JOIN targets t JOIN source_progress p ON p.target=t.handle
            WHERE j.job_id=%s AND p.scope='side:fxembed'""", (jid,)).fetchone(),
            {"state": "succeeded", "last_error_code": None, "coverage": "posts_only", "pages": 1,
             "cursor": "issuer-only", "opinion": "inconclusive", "preserved": True})

    def test_posts_only_timer_needs_its_own_completed_statuses_sweep_to_stop_reply_retries(self):
        jid = self.failed_handoff(checkpoint=True)
        self.db.execute("""UPDATE targets SET capture_policy='{"reply":false,"repost":false}' WHERE handle='folio'""")
        self.db.execute("""UPDATE jobs SET payload=jsonb_set(payload,'{pool}',
            '{"uid":"9","route":"replies","listing":true}') WHERE dedupe_key='side'""")
        queue(self.db, "timeline", "side:sweep:statuses", {
            "source": "fxembed", "handle": "folio", "anchorUserId": "9", "scope": "side:sweep:statuses",
            "profileRoute": "statuses", "recoveryRoute": "statuses", "backlog": True,
        })
        other = self.db.execute("""UPDATE jobs SET state='succeeded'
            WHERE dedupe_key='side:sweep:statuses' RETURNING job_id""").fetchone()
        self.db.execute("""INSERT INTO source_progress(scope,state,pages,provider,mode,target,endpoint)
            VALUES ('side:sweep:statuses:fxembed','endpoint_exhausted',8,'fxembed','timeline','folio',
                    'fxembed-v2-profile-statuses')""")
        for change in (
            "UPDATE targets SET capture_policy='{}'",
            """UPDATE targets SET capture_policy='{"reply":false,"repost":true}'""",
            "UPDATE targets SET state='disabled'",
            "UPDATE jobs SET state='ready' WHERE dedupe_key='side:sweep:statuses'",
            "UPDATE source_progress SET state='recent_scan' WHERE scope='side:sweep:statuses:fxembed'",
            "UPDATE source_progress SET cursor='more' WHERE scope='side:sweep:statuses:fxembed'",
            """UPDATE jobs SET payload=payload||'{"userId":"12"}' WHERE dedupe_key='side:sweep:statuses'""",
            """UPDATE jobs SET payload=payload||'{"anchorPostId":"30"}' WHERE dedupe_key='side'""",
            """UPDATE jobs SET payload=payload||'{"recent":true}' WHERE dedupe_key='side'""",
            """UPDATE jobs SET payload=payload||'{"scope":"other"}',dedupe_key='other'
               WHERE dedupe_key='side:sweep:statuses'""",
        ):
            with self.subTest(change=change), self.db.transaction(force_rollback=True):
                self.db.execute(change)
                jobs.public_recovery.reconcile_failed_listings(self.db)
                self.assertIsNone(self.db.execute("SELECT payload->'mergedInto' m FROM jobs WHERE job_id=%s",
                                                  (jid,)).fetchone()["m"])
        # The peer can finish the requested tab before the main reader
        # falls back to replies. A completed matching sweep is still
        # authoritative. Do not relax the route fence for unfinished reads.
        for change in (
            "",
            """UPDATE targets SET capture_policy='{"reply":true}'""",
            """UPDATE targets SET capture_policy='{"reply":false,"repost":true}'""",
            """UPDATE jobs SET payload=payload||'{"pageHistory":["different"]}' WHERE dedupe_key='side:sweep:statuses'""",
            """UPDATE jobs SET payload=payload #- '{pool,terminalHead}' WHERE dedupe_key='side'""",
            """UPDATE jobs SET payload=jsonb_set(payload,'{pool,uid}','"8"') WHERE dedupe_key='side'""",
            """UPDATE jobs SET payload=jsonb_set(payload,'{pool,next}','"ticket"') WHERE dedupe_key='side'""",
            """UPDATE jobs SET payload=jsonb_set(payload,'{pool,issue}','"pool_mixed"') WHERE dedupe_key='side'""",
            """UPDATE jobs SET payload=jsonb_set(payload,'{pool,outcome}','"interrupted"') WHERE dedupe_key='side'""",
            "UPDATE source_progress SET state='partial_scan' WHERE scope='side:sweep:statuses:fxembed'",
        ):
            with self.subTest(change=change), self.db.transaction(force_rollback=True):
                self.db.execute("""UPDATE jobs SET payload=jsonb_set(payload,'{pool}',
                    '{"uid":"9","route":"statuses","listing":true,"paged":true,"outcome":"end",
                      "pages":3,"terminalHead":"matching"}') WHERE dedupe_key='side'""")
                self.db.execute("""UPDATE jobs SET payload=payload||'{"pageHistory":["matching"]}'
                    WHERE dedupe_key='side:sweep:statuses'""")
                if change:
                    self.db.execute(change)
                jobs.public_recovery.reconcile_failed_listings(self.db)
                merged = self.db.execute("SELECT payload->'mergedInto' m FROM jobs WHERE job_id=%s", (jid,)).fetchone()
                self.assertEqual(merged["m"], None if change else other["job_id"])
        jobs.public_recovery.reconcile_failed_listings(self.db)
        self.assertEqual(self.db.execute("""SELECT j.state,last_error_code,j.payload->'mergedInto' m,
            p.state proof,p.cursor FROM jobs j JOIN source_progress p ON p.scope='side:fxembed' WHERE job_id=%s""",
            (jid,)).fetchone(), {"state": "paused", "last_error_code": "merged_sweep", "m": other["job_id"],
                                 "proof": "partial_scan", "cursor": "issuer-only"})

    def test_stalled_legacy_marker_is_checked_once_only_for_public_idle_same_tab(self):
        self.stalled_listing(legacy=True)
        for change in (
            "UPDATE targets SET state='disabled'",
            "UPDATE targets SET user_id='22'",
            "UPDATE jobs SET state='paused', last_error_code='manual_pause'",
            "UPDATE jobs SET payload=payload||'{\"privateUid\":\"9\"}'",
            "UPDATE jobs SET payload=payload||'{\"sourceRefused\":true}'",
            "UPDATE jobs SET payload=jsonb_set(payload,'{pool,issue}','\"pool_mixed\"')",
            "UPDATE jobs SET payload=jsonb_set(payload,'{pool,route}','\"media\"')",
            "UPDATE jobs SET run_after=now()+interval '30 minutes'",
            "UPDATE queue_job_sources SET last_ok=false",
            "UPDATE queue_job_sources SET last_at=now()",
            "UPDATE timeline_health SET pagination=false",
            "UPDATE timeline_health SET retry_at=now()-interval '1 minute'",
            "INSERT INTO provider_cooldowns VALUES ('fxembed_pool:statuses',now()+interval '1 hour')",
            "DELETE FROM source_progress",
        ):
            with self.subTest(change=change), self.db.transaction(force_rollback=True):
                self.db.execute(change)
                jobs.schedule(self.db)
                prior = self.db.execute("SELECT payload->'pool' old FROM jobs WHERE dedupe_key='side'").fetchone()["old"]
                self.assertTrue(prior.get("listing"))
        jobs.schedule(self.db)
        task = self.take()
        self.assertEqual(task["dedupe_key"], "side")
        self.assertEqual(task["payload"]["pool"]["priorPages"], 3)
        self.assertEqual(task["payload"]["pool"]["added"], 1)
        self.transport.return_value = {"results": [{**POST, "id": "12"}]}
        self.run_lease(task)
        jobs.schedule(self.db)
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.db.execute("DELETE FROM timeline_health")
        self.assertEqual(jobs.claim(self.db, lane="source")["attempts"], 3)

    def test_deferred_incremental_posts_can_finish_without_promoting_partial_coverage(self):
        self.interrupted_recent("statuses", coverageCheck="media_only", recheckPartial=False, backlog=True,
                                deferredRoute="statuses", coverageReview={"source": "pool"},
                                pageHistory=[jobs.digest(["10", "11"])])
        self.db.execute("""UPDATE targets SET state='waiting',capture_policy='{}',head_ids=ARRAY['23']""")
        self.recent_page([10, 11], "a")
        self.recent_page([19], "b")
        self.assertEqual(self.db.execute("""SELECT j.state,p.state proof,p.cursor,t.head_ids,t.last_success
             FROM jobs j CROSS JOIN source_progress p CROSS JOIN targets t WHERE j.dedupe_key='head'""").fetchone(),
             {"state": "succeeded", "proof": "posts_only", "cursor": "issuer-only",
              "head_ids": ["23"], "last_success": None})
        self.assertIsNone(jobs.claim(self.db, lane="pool"))

    def test_skipped_repost_page_advances_without_reading_post_or_exclusion_ids(self):
        self.independent_listing("statuses")
        self.db.execute("""UPDATE targets SET capture_policy='{"scheduled":false,"repost":false}'""")
        self.transport.return_value = {"results": [
            {**POST, "id": str(pid), "author": {"id": "88"}, "reposted_by": AUTHOR}
            for pid in range(101, 121)
        ], "poolPage": "p1." + "a"*64}
        task = self.take()
        with patch.object(self.db, "execute", wraps=self.db.execute) as calls:
            self.run_lease(task)
        self.assertEqual(task["payload"]["pool"]["pages"], 1)
        self.assertIn("next", task["payload"]["pool"])
        self.assertFalse(any("from exclusions where post_id=any" in str(c.args[0]).lower()
                             for c in calls.call_args_list))

    def test_recheck_selection_under_lock_if_the_policy_changes_during_a_read(self):
        for before in (False, True):
            with self.subTest(before=before), self.db.transaction(force_rollback=True):
                self.independent_listing("statuses")
                def configure(enabled):
                    self.db.execute("UPDATE targets SET capture_policy=jsonb_build_object('repost', %s::boolean)",
                                    (enabled,))

                def response(*args, enabled=not before, **kwargs):
                    configure(enabled)
                    return {"results": [
                        {**POST, "author": {"id": "88"}, "reposted_by": AUTHOR},
                        {**POST, "id": "11"},
                    ], "poolPage": "p1." + "x"*64}

                configure(before)
                self.transport.side_effect = response
                ingest_page(self.db, {"posts": [{**POST, "author": {"id": "88"}}]})
                self.run_lease(self.take())
                events = self.db.execute("""SELECT count(*) n FROM timeline_events WHERE event_kind='repost'
                                                AND owner_user_id='9' AND displayed_post_id='10'""").fetchone()
                self.assertEqual(events["n"], int(not before))
                self.assertEqual(self.db.execute("SELECT count(*) n FROM posts").fetchone()["n"], 2)

    def test_pool_keeps_first_and_last_observed_dates_through_an_empty_final_page(self):
        self.independent_listing("statuses")
        self.transport.side_effect = [
            {"results": [{**POST, "created_timestamp": 1714608000}], "poolPage": "p1." + "a"*64},
            {"results": [{**POST, "id": "11", "created_timestamp": 1714521600}], "poolPage": "p1." + "b"*64},
            {"results": []},
        ]
        for _ in range(3):
            self.run_lease(self.take())
        self.assertEqual(self.db.execute("""SELECT extract(epoch FROM observed_from)::bigint earliest,
                        extract(epoch FROM observed_until)::bigint latest, pages
                        FROM source_progress WHERE scope='side:fxembed'""").fetchone(),
                         {"earliest": 1714521600, "latest": 1714608000, "pages": 3})

    def test_pool_unknown_list_failure_keeps_only_the_category(self):
        self.independent_listing("statuses")
        self.transport.return_value = {"results": [{**POST, "author": {"id": "88"}}]}
        task = self.take()
        with self.assertRaises(sources.SourceError) as caught:
            self.run_lease(task)
        jobs.handle_failure(self.db, task, caught.exception)
        saved = self.db.execute("""SELECT payload->'pool' saved FROM jobs WHERE dedupe_key='side'""").fetchone()["saved"]
        self.assertEqual(saved["issue"], "timeline_owner_mismatch")
        self.assertNotIn("88", str(saved))
        self.assertIsNone(jobs.claim(self.db, lane="pool"))

    def test_pool_nested_and_flat_reposts_keep_the_owner_and_do_not_mix_in_foreign_rows(self):
        writer = {"id": "88", "screen_name": "writer"}
        inner = {**POST, "author": writer}
        flat = {**inner, "reposted_by": AUTHOR}
        nested = {**POST, "id": "11", "retweeted_tweet": inner}
        data = {"results": [flat, nested, inner, {**POST, "reposted_by": writer}]}
        for target in ("id:9", "FOLIO"):
            self.assertEqual(sources._pool_rows(data, target), [flat, nested])

    def test_pool_flat_reposts_belong_to_the_reposter_and_keep_the_ticket_when_filtered(self):
        original = {**POST, "author": {"id": "88", "screen_name": "writer"}, "reposted_by": AUTHOR}
        for enabled in (False, True):
            with self.subTest(enabled=enabled), self.db.transaction(force_rollback=True):
                self.independent_listing("statuses")
                if not enabled:
                    self.db.execute("""UPDATE targets SET capture_policy='{"scheduled":false,"repost":false}'""")
                self.transport.side_effect = [
                    {"results": [original], "poolPage": "p1." + "y" * 64},
                    {"results": [{**POST, "id": "11"}]},
                ]
                self.run_lease(self.take())
                self.run_lease(self.take())
                self.assertEqual(self.transport.call_args.args[1]["pool_page"], "p1." + "y" * 64)
                events = self.db.execute("""SELECT e.event_kind, p.author_user_id
                    FROM timeline_events e JOIN posts p ON p.post_id=e.displayed_post_id
                    WHERE e.owner_user_id='9' ORDER BY p.post_id""").fetchall()
                self.assertEqual([(e["event_kind"], e["author_user_id"]) for e in events],
                                 ([("repost", "88")] if enabled else []) + [("original", "9")])
                self.assertEqual(self.db.execute("SELECT count(*) n FROM posts").fetchone()["n"], 1 + enabled)

    def test_pool_repost_of_a_known_original_only_adds_the_missing_event(self):
        self.independent_listing("statuses")
        author = {"id": "88", "screen_name": "writer"}
        ingest_page(self.db, {"posts": [{**POST, "author": {"id": "88"}, "text": "preserve"}]})
        self.transport.return_value = {"results": [
            {**POST, "author": author, "reposted_by": AUTHOR},
            {**POST, "id": "11", "reposted_by": author},
            {**POST, "id": "12"},
        ]}
        self.run_lease(self.take())
        self.assertEqual(self.db.execute("""SELECT count(*) n FROM timeline_events WHERE
            owner_user_id='9' AND displayed_post_id='10' AND event_kind='repost'""").fetchone()["n"], 1)
        self.assertEqual(self.db.execute("SELECT count(*) n FROM post_versions WHERE post_id='10'").fetchone()["n"], 1)
        self.assertIsNone(self.db.execute("SELECT FROM posts WHERE post_id='11'").fetchone())

    def test_pool_repost_rejects_foreign_or_incomplete_owners_even_when_the_author_matches(self):
        for other in ({"id": "88"}, {"screen_name": "folio"}, "folio"):
            with self.subTest(other=other):
                with self.assertRaises(sources.SourceError) as caught:
                    sources._pool_rows({"results": [{**POST, "reposted_by": other}]}, "id:9")
                self.assertEqual(caught.exception.code, "timeline_owner_mismatch")

    def test_independent_verified_sweep_finishes_without_replaying_the_list(self):
        for route in ("media", "statuses"):
            with self.subTest(route=route), self.db.transaction(force_rollback=True):
                self.independent_listing(route)
                self.transport.side_effect = [
                    {"results": [POST], "poolPage": "p1." + "q" * 64},
                    {"results": [{**POST, "id": "9"}]},
                ]
                self.run_lease(self.take())
                self.assertIsNone(jobs.claim(self.db, lane="source"))
                self.run_lease(self.take())
                self.assertEqual(self.db.execute("SELECT state FROM jobs WHERE dedupe_key='side'").fetchone(),
                                 {"state": "succeeded"})
                self.assertIsNone(jobs.claim(self.db, lane="source"))
                self.assertEqual(self.db.execute(
                    "SELECT pages,cursor,endpoint FROM source_progress WHERE scope='side:fxembed'"
                ).fetchone(), {"pages": 2, "cursor": None, "endpoint": "fxembed-v2-profile-" + route})
                self.assertEqual(self.db.execute("SELECT state,last_success,capture_policy FROM targets").fetchone(),
                                 {"state": "waiting", "last_success": None, "capture_policy": {"scheduled": False}})

    def test_verified_empty_tail_finishes_only_after_data_and_two_distinct_empty_pages(self):
        self.independent_listing()
        self.transport.side_effect = [
            {"results": [POST], "poolPage": "p1." + "a" * 60},
            {"results": [], "poolPage": "p1." + "b" * 60},
            {"results": [], "poolPage": "p1." + "c" * 60},
        ]
        for _ in range(3):
            self.run_lease(self.take())
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.assertEqual(self.db.execute("SELECT pages,state FROM source_progress").fetchone(),
                         {"pages": 3, "state": "endpoint_exhausted"})
        outcome = self.db.execute("SELECT payload->'pool'->>'outcome' proof FROM jobs WHERE dedupe_key='side'")
        self.assertEqual(outcome.fetchone()["proof"], "endpoint_exhausted")

    def test_partial_or_looped_sweep_must_keep_its_independent_reader(self):
        ticket = "p1." + "c" * 64
        first = {"results": [POST], "poolPage": ticket}
        for responses in (
            [{"results": []}],
            [{"results": [], "poolPage": ticket}, {"results": [], "poolPage": "p1." + "d" * 60}],
            [first, first],
            [first, {"results": [POST]}],
            [first, {"results": [], "poolPage": "p1." + "d" * 60}, {"results": [], "poolPage": ticket}],
            [first, {"results": [{**POST, "id": "8"}], "poolPage": ticket}],
            [{**first, "has_next_page": True}, {"results": [{**POST, "id": "2"}]}],
            [first, {"results": [{**POST, "id": "8"}], "has_next_page": True}],
        ):
            with self.subTest(responses=responses), self.db.transaction(force_rollback=True):
                self.independent_listing()
                self.transport.side_effect = responses
                for _ in responses:
                    self.run_lease(self.take())
                self.assertIsNone(self.db.execute("SELECT 1 FROM source_progress WHERE scope='side:fxembed'").fetchone())
                self.assertEqual(jobs.claim(self.db, lane="source")["dedupe_key"], "side")

    def test_completed_peer_walk_leaves_the_original_checkpoint_and_budget_intact(self):
        self.independent_listing()
        self.db.execute("""INSERT INTO source_progress(scope,state,cursor,pages)
                         VALUES ('side:fxembed','in_progress','official-only',2)""")
        self.db.execute("UPDATE jobs SET last_error_code='http_500',attempts=2")
        self.transport.side_effect = [
            {"results": [POST], "poolPage": "p1." + "q" * 64},
            {"results": [{**POST, "id": "9"}]},
        ]
        for _ in range(2):
            self.run_lease(self.take())
        self.assertEqual(self.db.execute("SELECT state,pages,cursor FROM source_progress").fetchone(),
                         {"state": "in_progress", "pages": 2, "cursor": "official-only"})
        self.assertEqual(self.db.execute("SELECT state,attempts FROM jobs").fetchone(),
                         {"state": "ready", "attempts": 2})

    def test_an_aged_sweep_takes_one_turn_without_displacing_first_capture_or_ignoring_cooldown(self):
        for lane in ("source", "pool"):
            with self.subTest(lane=lane), self.db.transaction(force_rollback=True):
                self.independent_listing()
                self.db.execute("""UPDATE jobs SET run_after=now()-interval '15 minutes',
                                  updated_at=now()-interval '6 minutes'""")
                self.db.execute("INSERT INTO targets(handle,user_id,source,state) VALUES ('normal','8','fxembed','syncing')")
                queue(self.db, "timeline", "normal", {
                    "source": "fxembed", "handle": "normal", "anchorUserId": "8", "scope": "normal",
                })
                enqueue(self.db, [("handle", "brandnew")])
                first = jobs.claim(self.db, lane=lane)
                self.assertEqual(first["payload"]["handle"], "brandnew")
                jobs.release(self.db, first, "succeeded")
                with self.db.transaction(force_rollback=True):
                    self.db.execute("UPDATE jobs SET run_after=now()+interval '2 minutes' WHERE dedupe_key='side'")
                    self.assertEqual(jobs.claim(self.db, lane=lane)["dedupe_key"], "normal")
                aged = jobs.claim(self.db, lane=lane)
                self.assertEqual(aged["dedupe_key"], "side")
                jobs.release(self.db, aged, "ready", reset=True)
                self.assertEqual(jobs.claim(self.db, lane=lane)["dedupe_key"], "normal")

    def test_verified_pool_head_completes_when_no_reader_accepts_media_sweep(self):
        from worker import source_registry

        settings = source_registry.validate({"version": 1, "sources": [
            {"id": "pool", "operations": ["profile", "replies"]},
            {"id": "official", "enabled": False},
        ]})
        self.enterContext(patch.object(source_registry, "installed", return_value=settings))
        enqueue(self.db, [("handle", "folio")])
        self.transport.side_effect = [
            {"user": {**AUTHOR, "statuses": 2}},
            {"results": [POST], "poolPage": "p1." + "x" * 60},
            {"results": [{**POST, "id": "9"}]},
        ]
        for _ in range(3):
            self.run_lease(self.take())
        self.assertEqual(self.db.execute("SELECT state,head_ids FROM targets").fetchone(),
                         {"state": "waiting", "head_ids": ["10"]})
        self.assertEqual(self.db.execute("SELECT pages,cursor,endpoint FROM source_progress").fetchone(),
                         {"pages": 2, "cursor": None, "endpoint": "fxembed-v2-profile-replies"})
        self.assertEqual(self.transport.call_count, 3)

    def test_pool_finishes_new_account_without_replaying_entire_list(self):
        enqueue(self.db, [("handle", "folio")])
        self.transport.side_effect = [
            {"user": {**AUTHOR, "statuses":2}},
            {"results":[POST], "poolPage": "p1."+"x"*60},
            {"results":[{**POST,"id":"9"}]},
            {"results":[]},
        ]
        self.run_lease(self.take())
        self.run_lease(self.take())
        self.run_lease(self.take())
        media = self.take()
        self.assertEqual(media["payload"]["profileRoute"], "media")
        self.run_lease(media)
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.assertEqual(self.db.execute("SELECT state,head_ids FROM targets").fetchone(),
                         {"state":"waiting", "head_ids":["10"]})
        self.assertEqual(self.db.execute("SELECT pages,cursor FROM source_progress").fetchone(),
                         {"pages":3, "cursor":None})
        self.assertEqual(self.transport.call_count, 4)

    def test_pool_finishes_first_account_after_official_head_failure(self):
        for failure in (UpstreamError(503), TimeoutError()):
            with self.subTest(failure=failure), self.db.transaction(force_rollback=True):
                enqueue(self.db, [("handle", "folio")])
                old = jobs.claim(self.db, lane="source")
                jobs.handle_failure(self.db, old, failure)
                self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed',now()+interval '5 minutes')")
                self.transport.side_effect = [
                    {"user": {**AUTHOR, "statuses": 2}},
                    {"results": [POST], "poolPage": "p1." + "q" * 65},
                    {"results": [{**POST, "id": "9"}]},
                    {"results": []},
                ]
                for _ in range(3):
                    self.run_lease(self.take())
                media = self.take()
                self.assertEqual((media["job_id"], media["payload"]["profileRoute"]), (old["job_id"], "media"))
                self.run_lease(media)
                self.assertEqual(self.db.execute("SELECT state FROM jobs WHERE job_id=%s",
                                                 (old["job_id"],)).fetchone()["state"], "succeeded")
                self.assertEqual(self.db.execute("SELECT pages,cursor FROM source_progress").fetchone(),
                                 {"pages": 3, "cursor": None})

    def test_pool_head_after_transport_failure_never_closes_an_official_checkpoint(self):
        enqueue(self.db, [("handle", "folio")])
        old = jobs.claim(self.db, lane="source")
        jobs.handle_failure(self.db, old, UpstreamError(503))
        self.db.execute("""INSERT INTO source_progress(scope,state,cursor,pages)
                           VALUES (%s,'in_progress','official',2)""", (old["payload"]["scope"] + ":fxembed",))
        self.transport.side_effect = [{"user": AUTHOR}, {"results": [POST]}]
        self.run_lease(self.take())
        self.run_lease(self.take())
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.assertEqual(self.db.execute("SELECT state,pages,cursor FROM source_progress").fetchone(),
                         {"state": "in_progress", "pages": 2, "cursor": "official"})

    def test_unreliable_empty_pool_list_does_not_claim_full_coverage(self):
        enqueue(self.db, [("handle", "folio")])
        self.transport.side_effect = [{"user": {**AUTHOR,"statuses":50}}, {"results":[]}]
        self.run_lease(self.take())
        self.run_lease(self.take())
        resume = jobs.claim(self.db, lane="source")
        self.assertIsNone(resume["payload"].get("profileRoute"))
        self.assertIsNone(self.db.execute("SELECT 1 FROM source_progress").fetchone())

    def start_pages(self):
        self.transport.return_value = {
            "status": {**POST, "replies": 4}, "replies": [REPLY],
            "poolPage": "p1." + "t"*70, "has_next_page": True,
        }
        job = self.status()
        self.run_lease(job)
        self.db.execute("UPDATE jobs SET run_after=now()")
        return job

    def test_background_comment_ticket_ages_before_handoff_but_yields_to_new_heads(self):
        self.start_pages()
        self.db.execute("""UPDATE jobs SET priority=150, run_after=now()-interval '35 seconds'
                           WHERE dedupe_key='pool-test'""")
        for handle, uid in [("old","812"), ("new","813")]:
            self.db.execute("INSERT INTO targets(handle,user_id,source,state) VALUES (%s,%s,'fxembed','syncing')",
                            (handle,uid))
            queue(self.db,"timeline",handle,{"handle":handle,"source":"fxembed","scope":handle},
                  priority=jobs.FIRST_CAPTURE if handle=="new" else 100)
        self.assertEqual(self.take()["dedupe_key"], "new")
        resumed = self.take()
        self.assertEqual(resumed["dedupe_key"], "pool-test")
        self.transport.return_value = {"status":None, "replies":[{**REPLY, "id":"12"}]}
        self.run_lease(resumed)
        self.assertEqual(self.transport.call_args.args[1]["pool_page"], "p1."+"t"*70)
        self.assertEqual(self.take()["dedupe_key"], "old")

    def test_issuer_delay_schedules_just_the_next_page_and_releases_the_peer(self):
        from time import time

        for route in ("conversation", "media", "statuses"):
            with self.subTest(route=route), self.db.transaction(force_rollback=True):
                def respond(url, params, headers, route=route):
                    read = sources._attempt.get()
                    read.route = sources.pool_limits.route_for(url, params)
                    read.headers(200, {"X-Fx-Pool-Scope": route, "X-Fx-Pool-Next-Ms": "30000"})
                    return self.transport.return_value

                self.transport.side_effect = respond
                start = time()
                if route == "conversation":
                    first = self.start_pages()
                else:
                    self.independent_listing(route)
                    self.transport.return_value = {"results": [POST], "poolPage": "p1." + "t"*70}
                    first = self.take()
                    self.run_lease(first)
                snapshot = self.db.execute("SELECT payload->'pool' p FROM jobs WHERE job_id=%s",
                                           (first["job_id"],)).fetchone()["p"]
                self.assertEqual(snapshot["next"], "p1." + "t"*70)
                self.assertAlmostEqual(snapshot["retryAt"], start + 30, delta=2)
                self.assertNotIn("holdUntil", snapshot)
                self.assertIsNone(jobs.claim(self.db, lane="pool"))
                queue(self.db, "status", "other", {"source":"fxembed", "id":"981", "scope":"other"})
                self.assertEqual(self.take()["dedupe_key"], "other")
                with self.db.transaction(force_rollback=True):
                    self.assertEqual(jobs.claim(self.db, lane="source")["job_id"], first["job_id"])
                self.db.execute("UPDATE jobs SET payload=payload#-'{pool,retryAt}'")
                self.transport.return_value = (
                    {"status": None, "replies": [{**REPLY, "id": "12"}]} if route == "conversation"
                    else {"results": [{**POST, "id": "9"}]}
                )
                self.run_lease(self.take())
                self.assertEqual(self.transport.call_args.args[1]["pool_page"], snapshot["next"])
                record = self.db.execute("SELECT state, payload->'pool' p FROM jobs WHERE job_id=%s",
                                         (first["job_id"],)).fetchone()
                self.assertEqual(record["state"], "succeeded")
                self.assertNotIn("retryAt", record["p"])

    def test_pool_reads_its_own_comment_pages_without_an_official_replay(self):
        self.start_pages()
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.transport.return_value = {"status": None, "replies": [{**REPLY, "id":"12"}]}
        self.run_lease(self.take())
        self.assertEqual(self.transport.call_args.args[1]["pool_page"], "p1."+"t"*70)
        info = self.db.execute("SELECT payload->'pool' p FROM jobs WHERE dedupe_key='pool-test'").fetchone()["p"]
        self.assertEqual((info["pages"], info["added"]), (2,2))
        self.assertEqual(self.db.execute("SELECT reply_count, cursor FROM source_progress").fetchone(),
                         {"reply_count": 2, "cursor": None})
        self.assertTrue(self.db.execute("SELECT 1 FROM jobs WHERE state='succeeded' AND NOT payload->'pool' ? 'next'").fetchone())

    def test_interrupted_pool_replays_overlap_then_official_recovers_its_own_cursor(self):
        self.start_pages()
        continuation = self.take()
        jobs.handle_failure(self.db, continuation, UpstreamError(503))
        self.transport.return_value = {
            "status": {**POST, "replies": 4}, "replies": [REPLY], "cursor": {"bottom":"official"},
        }
        self.run_lease(jobs.claim(self.db, lane="source"))
        self.assertNotIn("pool_page", self.transport.call_args.args[1])
        self.assertFalse(self.transport.call_args.args[1].get("cursor"))
        self.db.execute("""UPDATE jobs SET run_after=now(),payload=payload#-'{pool,retryAt}'""")
        self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed',now()+interval '1 minute')")
        self.transport.return_value = {
            "status": None, "replies":[{**REPLY, "id":"12"}], "poolPage":"p1."+"q"*70, "has_next_page":True,
        }
        self.run_lease(self.take())
        self.assertEqual(self.transport.call_args.args[1]["pool_page"], "p1."+"t"*70)
        self.assertEqual(self.db.execute("SELECT cursor FROM source_progress").fetchone()["cursor"], "official")
        self.db.execute("UPDATE jobs SET run_after=now()")
        self.db.execute("DELETE FROM provider_cooldowns")
        self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed_pool',now()+interval '1 minute')")
        self.transport.return_value = {"status":None, "replies":[{**REPLY,"id":"12"},{**REPLY,"id":"13"}]}
        self.run_lease(jobs.claim(self.db, lane="source"))
        self.assertEqual(self.transport.call_args.args[1]["cursor"], "official")
        self.assertEqual(self.db.execute("SELECT reply_count FROM source_progress").fetchone()["reply_count"], 3)
        self.assertEqual(self.db.execute("SELECT count(*) n FROM post_versions").fetchone()["n"], 4)

    def test_pool_takes_an_interrupted_official_traversal_without_exporting_cursor(self):
        queue(self.db, "status", "pool-test", {"source": "fxembed", "id": "10", "scope": "pool-test"})
        self.transport.return_value = {
            "status": {**POST, "replies": 4}, "replies": [REPLY], "cursor": {"bottom":"official"},
        }
        self.run_lease(jobs.claim(self.db, lane="source"))
        self.db.execute("UPDATE jobs SET run_after=now()")
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed',now()+interval '1 minute')")
        self.transport.return_value = {
            "status": {**POST, "replies": 4}, "replies":[REPLY],
            "poolPage":"p1."+"r"*70, "has_next_page": True,
        }
        self.run_lease(self.take())
        self.assertFalse(self.transport.call_args.args[1].get("cursor"))
        self.assertNotIn("pool_page", self.transport.call_args.args[1])
        self.db.execute("UPDATE jobs SET run_after=now()")
        self.transport.return_value = {"status":None, "replies":[{**REPLY, "id":"12"}]}
        self.run_lease(self.take())
        self.assertEqual(self.db.execute("SELECT reply_count, cursor FROM source_progress").fetchone(),
                         {"reply_count": 2, "cursor": None})

    def test_complete_public_conversation_does_not_need_an_anonymous_lookup(self):
        self.transport.return_value = {"status": {**POST, "replies": 1}, "replies": [REPLY]}
        self.run_lease(self.status())
        self.assertTrue(self.db.execute("select 1 from jobs where state='succeeded'").fetchone())
        self.assertEqual(self.transport.call_count, 1)
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.assertIsNone(jobs.claim(self.db, lane="pool"))

    def test_unreadable_reply_does_not_requeue_the_public_post_or_its_media(self):
        self.transport.return_value = {
            "status": {
                **POST,
                "replies": 80,
                "media": {
                    "photos": [{"url": "https://pbs.twimg.com/media/example.jpg"}]
                },
            },
            "replies": [
                REPLY,
                {"id": "12", "replying_to_status": "10", "type": "tombstone"},
            ],
        }
        self.run_lease(self.status())
        self.transport.assert_called_once()
        progress = self.db.execute(
            "SELECT reply_count,reported_replies,reply_state FROM source_progress WHERE scope='pool-test:fxembed'"
        ).fetchone()
        self.assertEqual(
            progress,
            {"reply_count": 1, "reported_replies": 80, "reply_state": "visible_only"},
        )
        states = self.db.execute(
            "SELECT job_type,state FROM jobs ORDER BY job_type"
        ).fetchall()
        self.assertEqual(
            states,
            [
                {"job_type": "download", "state": "ready"},
                {"job_type": "status", "state": "succeeded"},
            ],
        )
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.assertIsNone(jobs.claim(self.db, lane="pool"))

    def test_public_partial_waits_for_issuer_window_then_can_use_pool_once(self):
        self.transport.return_value = {
            "status": {**POST, "replies": 4}, "replies": [REPLY], "cursor": {"bottom": "old"},
        }
        self.run_lease(self.status())
        self.db.execute("""UPDATE jobs SET payload=jsonb_set(payload,'{pool}','{"status":true}'),
                           run_after=now()""")
        lease = jobs.claim(self.db, lane="source")
        exc = UpstreamError(403)
        exc.generic_forbidden = True
        jobs.handle_failure(self.db, lease, exc)
        self.assertEqual(self.db.execute("SELECT last_error_code FROM jobs").fetchone()["last_error_code"],
                         "issuer_retry")
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.db.execute("UPDATE jobs SET run_after=now(),payload=jsonb_set(payload,'{publicReview,until}','0')")
        self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed',now()+interval '1 minute')")
        self.db.execute("INSERT INTO public_target_holds VALUES ('fxembed','post:10',now()+interval '1 minute')")
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.db.execute("DELETE FROM public_target_holds")
        self.run_lease(self.take())
        self.assertFalse(self.transport.call_args.args[1].get("cursor"))
        self.db.execute("UPDATE jobs SET run_after=now()-interval '2 minutes'")
        self.assertIsNone(jobs.claim(self.db, lane="pool"))

    def test_stalled_old_pool_head_can_upgrade_once_without_detouring_a_healthy_turn(self):
        self.transport.return_value = {
            "status": {**POST, "replies": 4}, "replies": [REPLY], "cursor": {"bottom": "old"},
        }
        self.run_lease(self.status())
        self.db.execute("""UPDATE jobs SET payload=jsonb_set(payload,'{pool}','{"status":true}'),
                           run_after=now()""")
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.db.execute("UPDATE jobs SET run_after=now()-interval '2 minutes'")
        self.run_lease(self.take())
        self.db.execute("UPDATE jobs SET run_after=now()-interval '2 minutes'")
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.assertEqual(jobs.claim(self.db,lane="source")["payload"]["id"],"10")

    def test_partial_status_continues_once_without_copying_a_pool_token_or_reingesting_replies(self):
        self.transport.return_value = {
            "status": {**POST, "replies": 2}, "replies": [REPLY], "cursor": {"bottom": "discard"},
        }
        task = self.status()
        self.run_lease(task)
        scope = "pool-test:fxembed"
        partial = self.db.execute(
            "select reply_count,cursor,reply_state from source_progress where scope=%s", (scope,)
        ).fetchone()
        self.assertEqual(partial, {"reply_count": 1, "cursor": None, "reply_state": "partial"})
        self.db.execute("update jobs set run_after=now()")
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        resume = jobs.claim(self.db, lane="source")
        self.assertEqual(resume["job_id"], task["job_id"])
        self.transport.return_value = {
            "status": {**POST, "replies": 2}, "replies": [REPLY, {**REPLY, "id": "12"}],
        }
        self.run_lease(resume)
        self.assertFalse(self.transport.call_args.args[0].startswith(pool_client.ORIGIN))
        self.assertIsNone(self.transport.call_args.args[1].get("cursor"))
        final = self.db.execute(
            "select reply_count,reply_state from source_progress where scope=%s", (scope,)
        ).fetchone()
        self.assertEqual(final, {"reply_count": 2, "reply_state": "endpoint_exhausted"})

    def test_pool_rejected_replies_keep_only_category_before_handoff(self):
        task = self.status()
        self.transport.return_value = {"status": POST, "replies": ["rejected-extra-content"]}
        with self.assertRaises(sources.SourceError) as caught:
            self.run_lease(task)
        self.assertEqual(caught.exception.code, "invalid_response")
        jobs.handle_failure(self.db, task, caught.exception)
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        normal = jobs.claim(self.db, lane="source")
        self.assertEqual(normal["job_id"], task["job_id"])
        self.assertEqual(normal["attempts"], 1)
        self.assertEqual(normal["payload"]["pool"], {"status": True, "paged": True, "issue": "invalid_replies"})
        self.assertNotIn("rejected-extra-content", str(normal["payload"]))
        self.assertFalse(self.db.execute("SELECT 1 FROM posts").fetchone())

    def test_pool_missing_root_is_distinct_from_transport_wait(self):
        task = self.status()
        self.transport.return_value = {"status": {**POST, "id": "31"}, "replies": []}
        with self.assertRaises(sources.SourceError) as caught:
            self.run_lease(task)
        jobs.handle_failure(self.db, task, caught.exception)
        saved = jobs.claim(self.db, lane="source")["payload"]["pool"]
        self.assertEqual(saved["issue"], "status_unavailable")
        self.assertNotIn("missing", saved)
        self.assertNotIn("31", str(saved))

    def test_pool_unknown_conversation_issue_is_never_stored_verbatim(self):
        task = self.status()
        error = sources.SourceError("rejected-extra-content", "untrusted-category")
        jobs.handle_failure(self.db, task, error)
        saved = jobs.claim(self.db, lane="source")["payload"]["pool"]
        self.assertEqual(saved, {"status": True, "paged": True, "issue": "conversation_unavailable"})

    def test_transient_failure_gives_job_back_without_any_charge_or_second_pool_call(self):
        task = self.status()
        jobs.handle_failure(self.db, task, UpstreamError(502))
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        normal = jobs.claim(self.db, lane="source")
        self.assertEqual(normal["attempts"], 1)
        self.assertTrue(normal["payload"]["pool"]["status"])
        self.assertEqual(normal["job_id"], task["job_id"])

    def test_refusal_does_not_trigger_switch_or_alter_account_status(self):
        task = self.status()
        jobs.handle_failure(self.db, task, UpstreamError(403))
        job = self.db.execute("select state,last_error_code from jobs where job_id=%s", (task["job_id"],)).fetchone()
        self.assertEqual(job, {"state": "paused", "last_error_code": "http_403"})
        self.assertFalse(self.db.execute("select 1 from remote_accounts").fetchone())
        self.assertIsNone(jobs.claim(self.db, lane="source"))

    def test_optional_call_marks_stage_and_is_not_repeated_by_active_workers(self):
        queue(self.db, "status", "fallback", {"source": "fxembed", "id": "10"})
        task = jobs.claim(self.db, lane="source")
        self.transport.side_effect = UpstreamError(502)
        with jobs.pool_scope(task, self.db):
            error = UpstreamError(500)
            error.provider = "fxembed"
            self.assertIsNone(sources._pool_page(error, "/2/status/10", {}))
            self.assertIsNone(sources._pool_page(error, "/2/status/10", {}))
            jobs.release(self.db, task, "ready")
        self.assertEqual(self.transport.call_count, 1)
        self.assertIsNone(jobs.claim(self.db, lane="pool"))

    def listing(self):
        self.db.execute("INSERT INTO targets(handle,user_id,source,state) VALUES ('folio','9','fxembed','syncing')")
        queue(self.db, "timeline", "history", {
            "source": "fxembed", "handle": "folio", "anchorUserId": "9",
            "profileRoute": "statuses", "scope": "history",
        })
        self.db.execute("""INSERT INTO source_progress(scope,state,cursor,pages)
            VALUES ('history:fxembed','in_progress','old-official',6)""")
        self.db.execute("UPDATE jobs SET attempts=2,last_error_code='http_500',run_after=now()+interval '10 minutes'")
        self.transport.return_value = {"results": [POST], "poolPage": "p1." + "q" * 66}
        first = self.take()
        self.run_lease(first)
        return first

    def test_takeover_prevents_recovered_provider_preemption_and_releases_on_repeated_page(self):
        first = self.listing()
        self.db.execute("UPDATE jobs SET run_after=now()")
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        with patch.dict("os.environ", {"FXEMBED_SECONDARY_ORIGIN": "https://mirror.example.org"}):
            self.assertIsNone(jobs.claim(self.db, lane="mirror"))
        next_job = self.take()
        self.assertEqual(next_job["job_id"], first["job_id"])
        self.assertEqual(next_job["attempts"], 2)
        with self.assertRaises(jobs.LostLease):
            jobs.fence(self.db, first)
        self.transport.return_value = {"results": [POST], "poolPage": "p1." + "n" * 66}
        self.run_lease(next_job)
        self.assertEqual(self.transport.call_args.args[1]["pool_page"], "p1." + "q" * 66)
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        primary = jobs.claim(self.db, lane="source")
        self.assertEqual(primary["payload"]["pool"]["pages"], 2)
        self.assertNotIn("next", primary["payload"]["pool"])
        self.assertEqual(self.db.execute(
            "SELECT cursor FROM source_progress WHERE scope='history:fxembed'"
        ).fetchone()["cursor"], "old-official")

    def recent_head(self, route="replies", **extra):
        ingest_page(self.db, {"posts": [{**POST, "id": str(i)} for i in (10, 11, 12)]})
        self.db.execute("""INSERT INTO targets(handle,user_id,source,state,head_ids)
                           VALUES ('folio','9','fxembed','syncing',ARRAY['10','11'])""")
        self.db.execute("UPDATE users SET fx_profile_checked_at=now() WHERE user_id='9'")
        queue(self.db, "timeline", "head", {
            "source": "fxembed", "handle": "folio", "anchorUserId": "9", "userId": "9", "recent": True,
            "headRoute": route, "scope": "head", "anchors": ["10", "11"],
            "listingHeads": {route: ["10", "11"]}, "refreshProfile": True, **extra,
        })

    def recent_page(self, ids, token, **extra):
        self.transport.return_value = {
            "results": [{**POST, "id": str(i)} for i in ids],
            "poolPage": "p1." + token * 66, **extra,
        }
        self.run_lease(self.take())

    def interrupted_recent(self, route="replies", **extra):
        request = {"profileRoute": route, "anchors": [], "matchedAnchors": True, "listedStatuses": True,
                   "refreshProfile": False, **extra}
        self.recent_head(route, **request)
        if route == "statuses":
            self.db.execute("""UPDATE targets SET capture_policy='{"reply":false}'""")
        self.db.execute("""INSERT INTO source_progress(scope,state,cursor,pages,provider,mode,target,endpoint)
                        VALUES ('head:fxembed','in_progress','issuer-only',1,'fxembed','timeline','folio',%s)""",
                        ("fxembed-v2-profile-" + route,))
        self.db.execute("""INSERT INTO timeline_health(source,route,pagination,retry_at)
                        VALUES ('official',%s,true,now()+interval '1 hour')""", (route,))

    def reply_head_with_context(self, parents, *, partial=False):
        self.interrupted_recent()
        self.transport.return_value = {
            "results": [*parents, {**POST, "replying_to": {"status": "8"}}, {**POST, "id": "11"}],
            "poolPage": "p1." + "a" * 66, "partial": partial,
        }
        self.run_lease(self.take())
        self.recent_page([12], "b")
        # Neither a parent nor a bystander can create an author or an event.
        self.assertIsNone(self.db.execute("SELECT FROM users WHERE user_id<>'9'").fetchone())
        self.assertIsNone(self.db.execute("SELECT FROM posts WHERE post_id IN ('7','8')").fetchone())
        return self.db.execute("""SELECT j.state, p.cursor, p.state coverage FROM jobs j
                                  CROSS JOIN source_progress p WHERE j.dedupe_key='head'""").fetchone()

    def test_filtered_context_on_a_matching_checkpoint_can_bridge_only_identical_public_pages(self):
        from psycopg.types.json import Jsonb

        foreign = {**POST, "id": "30", "author": {"id": "23"}}
        for case in ("same", "changed", "empty-gap", "partial", "wrong-order", "new-filtered-page"):
            with self.subTest(case=case), self.db.transaction(force_rollback=True):
                jid = self.failed_handoff(checkpoint=True)
                history = [jobs.digest(["10", "11"]), jobs.digest(["12", "13"])]
                if case == "wrong-order":
                    history.reverse()
                self.db.execute("UPDATE source_progress SET pages=%s", (3 if case == "empty-gap" else 2,))
                self.db.execute("UPDATE jobs SET payload=jsonb_set(payload,'{pageHistory}',%s)", (Jsonb(history),))
                jobs.schedule(self.db)
                for n, token in enumerate(("a", "b")):
                    rows = [foreign, {**POST, "id": str(10 + n * 2)}, {**POST, "id": str(11 + n * 2)}]
                    if case == "changed" and n == 0:
                        rows[-1]["id"] = "99"
                    self.transport.return_value = {"results": rows, "poolPage": "p1." + token * 66,
                                                   "partial": case == "partial" and not n}
                    self.run_lease(self.take())
                self.transport.return_value = {"results": [{**POST, "id": "14"}]
                                               + ([foreign] if case == "new-filtered-page" else [])}
                self.run_lease(self.take())
                row = self.db.execute("""SELECT j.state,p.state verified,p.cursor FROM jobs j
                    JOIN source_progress p ON p.scope=(j.payload->>'scope')||':fxembed' WHERE j.job_id=%s""",
                    (jid,)).fetchone()
                self.assertEqual(row["state"], "succeeded" if case == "same" else "ready")
                self.assertEqual(row["verified"], "endpoint_exhausted" if case == "same" else "partial_scan")
                self.assertEqual(row["cursor"], "issuer-only")
                self.assertIsNone(self.db.execute("SELECT FROM posts WHERE post_id='30'").fetchone())

    def test_duplicate_thread_context_needs_distinct_children_and_identical_records(self):
        parent = {**POST, "id": "8", "author": {"id": "88"}}
        first = {**POST, "replying_to_status": "8"}
        second = {**first, "id": "11"}
        for more, valid in (
            ([dict(parent), second], True),
            ([dict(first), second], True),
            ([dict(parent), dict(first)], False),
            ([{**parent, "author": {"id": "77"}}, second], False),
            ([{**parent, "text": "changed"}, second], False),
            ([{**first, "replying_to_status": "7"}, second], False),
        ):
            with self.subTest(more=more), self.db.transaction(force_rollback=True):
                self.interrupted_recent()
                self.transport.return_value = {"results": [parent, first, *more], "poolPage": "p1." + "a" * 66}
                self.run_lease(self.take())
                self.recent_page([12], "b")
                row = self.db.execute("SELECT state FROM jobs WHERE dedupe_key='head'").fetchone()
                self.assertEqual(row["state"] == "succeeded", valid)
                self.assertIsNone(self.db.execute("SELECT FROM posts WHERE post_id='8'").fetchone())

    def test_incremental_confirmed_first_page_can_use_exact_issuer_witness_only(self):
        other = {**POST, "id": "8", "author": {"id": "88"}}
        for case in ("same", "partial", "no-match", "other-owner", "second-foreign", "unknown", "promotion"):
            with self.subTest(case=case), self.db.transaction(force_rollback=True):
                history = jobs.digest(["10"] if case == "no-match" else ["10", "11"])
                self.interrupted_recent(pageHistory=[history])
                context = dict(other)
                if case == "other-owner":
                    context["reposted_by"] = {"id": "77"}
                elif case == "unknown":
                    context["author"] = {}
                elif case == "promotion":
                    context["recommended"] = True
                self.transport.return_value = {
                    "results": [context, POST, {**POST, "id": "11"}],
                    "poolPage": "p1." + "a" * 66, "partial": case == "partial",
                }
                self.run_lease(self.take())
                self.transport.return_value = {
                    "results": [{**POST, "id": "12"}] + ([other] if case == "second-foreign" else []),
                    "poolPage": "p1." + "b" * 66,
                }
                self.run_lease(self.take())
                self.assertIsNone(self.db.execute("SELECT FROM posts WHERE post_id='8'").fetchone())
                self.assertEqual(self.db.execute("SELECT state FROM source_progress").fetchone()["state"],
                                 "recent_scan" if case == "same" else "in_progress")

    def test_failed_timer_can_reverify_a_known_pair_or_interrupted_mixed_walk_once(self):
        for case in ("known", "mixed", "standby", "partial", "cold"):
            with self.subTest(case=case), self.db.transaction(force_rollback=True):
                jid = self.failed_handoff(checkpoint=True, mixed=case in ("mixed", "standby"))
                self.db.execute("""UPDATE targets SET state='syncing',head_ids=ARRAY['10','11']""")
                self.db.execute("""UPDATE source_progress SET state='in_progress',pages=1""")
                self.db.execute("""UPDATE jobs SET payload=(payload-'backlog')||'{"recent":true,
                    "matchedAnchors":true,"anchors":[],"listingHeads":{"replies":["10","11"]}}'::jsonb
                    WHERE job_id=%s""", (jid,))
                if case in ("mixed", "standby"):
                    self.db.execute("""UPDATE jobs SET payload=jsonb_set(payload,'{pool,outcome}','"interrupted"')""")
                if case == "standby":
                    self.db.execute("""UPDATE jobs SET payload=jsonb_set(payload,'{pool,standby}','true')""")
                if case == "partial":
                    self.db.execute("""UPDATE jobs SET payload=payload||'{"backlog":true}'::jsonb""")
                    self.db.execute("UPDATE source_progress SET state='partial_scan'")
                    self.db.execute("UPDATE targets SET state='waiting'")
                if case == "cold":
                    self.db.execute("UPDATE jobs SET attempts=1")
                    self.db.execute("""INSERT INTO timeline_health(source,route,pagination,level,retry_at)
                        VALUES ('official','replies',true,3,now()+interval '3 minutes')""")
                jobs.schedule(self.db)
                self.recent_page([10, 11], "a")
                self.recent_page([12], "b")
                result = self.db.execute("""SELECT j.state,p.state verified,p.cursor FROM jobs j
                    JOIN source_progress p ON p.scope=(j.payload->>'scope')||':fxembed' WHERE j.job_id=%s""", (jid,)).fetchone()
                self.assertEqual(result, {"state": "succeeded", "verified": "recent_scan", "cursor": "issuer-only"})

    def test_public_parents_can_explain_filtered_rows_without_entering_the_archive(self):
        parent = {**POST, "id": "8", "author": {"id": "88"}, "replying_to_status": "7"}
        root = {**POST, "id": "7", "author": {"id": "77"}}
        self.assertEqual(self.reply_head_with_context([root, parent]),
                         {"state": "succeeded", "cursor": "issuer-only", "coverage": "recent_scan"})

    def test_unrelated_or_ambiguous_rows_never_certify_a_filtered_page(self):
        parent = {**POST, "id": "8", "author": {"id": "88"}}
        for extras, partial in (
            ([parent, {**parent, "id": "7"}], False), ([parent, parent], False),
            ([{**parent, "reposted_by": {"id": "13"}}], False), ([parent], True),
            ([{**parent, "replying_to_status": "8"}], False), ([{**parent, "author": {}}], False),
            ([{**parent, "type": "user_card"}], False),
        ):
            with self.subTest(extras=extras, partial=partial), self.db.transaction(force_rollback=True):
                self.assertEqual(self.reply_head_with_context(extras, partial=partial),
                                 {"state": "ready", "cursor": "issuer-only", "coverage": "in_progress"})

    def test_verified_peer_stops_at_an_already_matched_incremental_boundary(self):
        for route in ("replies", "statuses"):
            with self.subTest(route=route), self.db.transaction(force_rollback=True):
                self.interrupted_recent(route)
                if route == "statuses":
                    self.db.execute("""UPDATE jobs SET last_error_code='http_500',
                        payload=payload||jsonb_build_object('publicHandoff',jsonb_build_object(
                        'job',job_id,'failed','fxembed','error','http_500','lease',lease_token))""")
                self.recent_page([10, 11], "x")
                self.assertNotIn("pool_page", self.transport.call_args.args[1])
                self.assertEqual(self.db.execute("SELECT state FROM jobs").fetchone()["state"], "ready")
                self.recent_page([12], "y")
                self.assertEqual(self.transport.call_args.args[1]["pool_page"], "p1."+"x"*66)
                self.assertIsNone(jobs.claim(self.db, lane="pool"))
                self.assertEqual(self.db.execute("""SELECT j.state,j.payload->'pool' ? 'next' AS ticket,
                    p.cursor,p.pages,p.state AS coverage,t.last_success IS NOT NULL AS done,t.head_ids
                    FROM jobs j CROSS JOIN targets t CROSS JOIN source_progress p
                    WHERE j.dedupe_key='head'""").fetchone(), {"state": "succeeded", "ticket": False,
                    "cursor": "issuer-only", "pages": 1, "coverage": "recent_scan", "done": True,
                    "head_ids": ["10","11"]})

    def test_restored_replies_can_confirm_an_increment_after_a_reduced_previous_scan(self):
        for previous in ("media_only", "posts_only"):
            with self.subTest(previous=previous), self.db.transaction(force_rollback=True):
                self.interrupted_recent(coverageCheck=previous, recheckPartial=False)
                self.recent_page([10, 11], "x")
                self.recent_page([12], "y")
                self.assertIsNone(jobs.claim(self.db, lane="pool"))
                self.assertEqual(self.db.execute("""SELECT j.state, p.state proof, p.cursor, p.pages,
                    t.last_success IS NOT NULL done FROM jobs j CROSS JOIN source_progress p CROSS JOIN targets t
                    WHERE j.dedupe_key='head'""").fetchone(), {"state": "succeeded", "proof": "recent_scan",
                    "cursor": "issuer-only", "pages": 1, "done": True})

    def test_partial_or_unconfirmed_recovery_does_not_remove_the_original_checkpoint(self):
        for route, flags in (
            ("replies", {"recheckPartial": True}),
            ("replies", {}),
            ("replies", {"coverageReview": {"source": "pool"}}),
            ("replies", {"forceNext": "profile"}),
            ("statuses", {}),
        ):
            with self.subTest(route=route, flags=flags), self.db.transaction(force_rollback=True):
                self.interrupted_recent(route, coverageCheck="media_only", **flags)
                self.recent_page([10, 11], "x")
                self.recent_page([12], "y")
                self.assertEqual(self.db.execute("""SELECT j.state, p.state proof, p.cursor, t.last_success
                    FROM jobs j CROSS JOIN source_progress p CROSS JOIN targets t
                    WHERE j.dedupe_key='head'""").fetchone(), {"state": "ready", "proof": "in_progress",
                    "cursor": "issuer-only", "last_success": None})

    def test_confirmed_recent_head_can_finish_at_a_verified_empty_tail(self):
        for final in ("end", "two gaps", "resumed", "repeat", "cycle", "missing", "partial"):
            with self.subTest(final=final), self.db.transaction(force_rollback=True):
                self.interrupted_recent()
                self.recent_page([10] if final == "missing" else [10, 11], "x")
                if final == "end":
                    self.recent_page([], "y", poolPage=None)
                else:
                    self.recent_page([], "y", **({"partial": True} if final == "partial" else {}))
                    self.assertIsNone(self.db.execute("SELECT last_success FROM targets").fetchone()["last_success"])
                    token = {"repeat": "y", "cycle": "x"}.get(final, "z")
                    self.recent_page([12] if final == "resumed" else [], token)
                completed = final in ("end", "two gaps", "resumed")
                self.assertEqual(self.db.execute("""SELECT j.state, p.state proof, p.cursor, p.pages,
                     t.last_success IS NOT NULL done FROM jobs j CROSS JOIN source_progress p CROSS JOIN targets t
                     WHERE j.dedupe_key='head'""").fetchone(), {
                     "state": "succeeded" if completed else "ready",
                     "proof": "recent_scan" if completed else "in_progress",
                     "cursor": "issuer-only", "pages": 1, "done": completed})

    def test_incremental_takeover_keeps_an_unconfirmed_checkpoint_and_parks_repeated_overlap(self):
        for case in ("unverified", "missing", "replayed", "moved", "wrong endpoint", "superseded", "partial"):
            with self.subTest(case=case), self.db.transaction(force_rollback=True):
                self.interrupted_recent()
                self.recent_page([10] if case == "missing" else [10, 11], "x",
                                 **({"partial": True} if case == "unverified" else {}))
                if case == "moved":
                    self.db.execute("UPDATE targets SET head_ids=ARRAY['18']")
                elif case == "wrong endpoint":
                    self.db.execute("UPDATE source_progress SET endpoint='fxembed-v2-profile-media'")
                elif case == "superseded":
                    self.db.execute("UPDATE source_progress SET pages=3")
                elif case == "partial":
                    self.db.execute("""UPDATE jobs SET payload=payload||'{"recheckPartial":true}'::jsonb""")
                self.recent_page([10, 11] if case == "replayed" else [12], "y")
                self.assertEqual(self.db.execute("SELECT state FROM jobs WHERE dedupe_key='head'").fetchone()["state"],
                                 "ready")
                self.assertEqual(self.db.execute("SELECT state,cursor FROM source_progress").fetchone(),
                                 {"state": "in_progress", "cursor": "issuer-only"})
                self.assertIsNone(self.db.execute("SELECT last_success FROM targets").fetchone()["last_success"])
                if case in ("unverified", "missing"):
                    self.assertIsNone(jobs.claim(self.db, lane="pool"))
                    self.db.execute("DELETE FROM timeline_health")
                    self.assertEqual(jobs.claim(self.db, lane="source")["payload"]["pool"]["next"], "p1."+"y"*66)

    def test_pending_overlap_does_not_pin_future_runs_or_restart_the_pool_on_detach(self):
        for case in ("regular", "once", "progressing", "not matched", "approved pause", "fresh"):
            with self.subTest(case=case), self.db.transaction(force_rollback=True):
                self.interrupted_recent()
                self.recent_page([10], "x", partial=True)
                self.recent_page([12], "y")
                self.db.execute("UPDATE timeline_health SET level=3")
                if case != "fresh":
                    self.db.execute("UPDATE source_progress SET updated_at=now()-interval '20 minutes'")
                if case == "once":
                    self.db.execute("""UPDATE targets SET capture_policy='{"scheduled":false}'""")
                elif case == "progressing":
                    self.db.execute("UPDATE jobs SET payload=payload #- '{pool,matchedOverlap}'")
                elif case == "not matched":
                    self.db.execute("""UPDATE jobs SET payload=payload||'{"matchedAnchors":false}'::jsonb""")
                elif case == "approved pause":
                    self.db.execute("UPDATE jobs SET state='paused',last_error_code='manual_pause'")
                jobs.public_recovery.release_stalled_heads(self.db, 3600)
                row = self.db.execute("""SELECT t.state,t.last_success,j.payload?'backlog' detached,
                    p.cursor, j.payload->'pool'->>'next' ticket, j.attempts
                    FROM targets t CROSS JOIN jobs j CROSS JOIN source_progress p
                    WHERE j.dedupe_key='head'""").fetchone()
                detached = case in ("regular", "once")
                self.assertEqual(row, {"state": "waiting" if detached else "syncing", "last_success": None,
                    "detached": detached, "cursor": "issuer-only", "ticket": "p1."+"y"*66, "attempts": 0})
                if detached:
                    self.assertIsNone(jobs.claim(self.db, lane="pool"))
                    self.db.execute("DELETE FROM timeline_health")
                    restored = jobs.claim(self.db, lane="source")
                    self.assertEqual(restored["dedupe_key"], "head")
                    self.assertEqual(restored["payload"]["deferredRoute"], "replies")

    def test_incremental_overlap_limit_does_not_truncate_a_history_walk(self):
        for options in ({"backlog": True}, {"matchedAnchors": False, "anchors": ["21"]}):
            with self.subTest(options=options), self.db.transaction(force_rollback=True):
                self.interrupted_recent(**options)
                self.recent_page([10, 11], "x")
                self.recent_page([12], "y")
                self.recent_page([14], "z")
                self.assertEqual(self.db.execute("SELECT state FROM jobs WHERE dedupe_key='head'").fetchone()["state"],
                                 "ready")
                self.assertIsNotNone(self.db.execute("SELECT FROM posts WHERE post_id='14'").fetchone())

    def test_full_verified_replies_walk_can_replace_a_degraded_timer_with_no_replies_anchors(self):
        # A prior media-only scan has no reply boundary. A certified end is
        # stronger proof than asking the other reader to replay the whole walk.
        for case in ("complete", "gap", "partial", "stale", "changed", "replay", "unconfirmed"):
            with self.subTest(case=case), self.db.transaction(force_rollback=True):
                self.recent_head("media", coverageCheck="media_only")
                if case == "stale":
                    self.db.execute("UPDATE users SET fx_profile_checked_at=NULL")
                self.recent_page([20, 19, 18], "a")
                self.recent_page([17, 16], "b", **({"partial": True} if case == "partial" else {}))
                if case == "changed":
                    self.db.execute("UPDATE targets SET head_ids=ARRAY['20']")
                if case == "unconfirmed":
                    self.db.execute("""UPDATE jobs SET payload=payload #- '{pool,restoreHead}'""")
                if case == "gap":
                    self.recent_page([], "c")
                rows = [20, 19, 18] if case == "replay" else [15]
                self.transport.return_value = {"results": [{**POST, "id": str(n)} for n in rows]}
                self.run_lease(self.take())
                task = self.db.execute("SELECT state,payload FROM jobs WHERE dedupe_key='head'").fetchone()
                if case in ("complete", "gap"):
                    self.assertEqual(task["state"], "succeeded")
                    self.assertEqual(task["payload"]["pool"]["outcome"], "endpoint_exhausted")
                    self.assertEqual(task["payload"]["listingHeads"]["media"], ["10", "11"])
                    self.assertEqual(task["payload"]["listingHeads"]["replies"], ["20", "19", "18"])
                    self.assertEqual(self.db.execute("SELECT head_ids FROM targets").fetchone()["head_ids"],
                                     ["20", "19", "18"])
                    self.assertIsNone(jobs.claim(self.db, lane="source"))
                else:
                    self.assertEqual(task["state"], "ready")
                    self.assertIsNone(self.db.execute("SELECT FROM source_progress WHERE scope='head:fxembed'").fetchone())

    def test_timer_reuses_a_complete_prior_peer_page_beyond_the_six_saved_ids(self):
        for case in ("end", "gap", "different", "shorter", "missing", "swapped", "other-tab", "other-owner",
                     "foreign", "prior-failure", "partial", "moved", "ticket-cycle"):
            with self.subTest(case=case), self.db.transaction(force_rollback=True):
                first = [str(i) for i in range(48, 40, -1)]
                ingest_page(self.db, {"posts": [{**POST, "id": pid} for pid in first]})
                peer = {"uid": "7" if case == "other-owner" else "9", "pages": 3,
                        "route": "statuses" if case == "other-tab" else "replies",
                        "listing": True, "paged": True, "outcome": "end",
                        "terminalHead": jobs.digest(sorted(first))}
                if case == "missing":
                    peer.pop("terminalHead")
                self.recent_head("media", pool=peer, listingHeads={"media": ["10", "11"], "replies": first[:6]})
                self.db.execute("""UPDATE jobs SET state=%s,created_at=now()-interval '65 minutes',
                    updated_at=now()-interval '1 hour' WHERE dedupe_key='head'""",
                                ("paused" if case == "prior-failure" else "succeeded",))
                self.db.execute("""INSERT INTO source_progress(scope,state,pages,provider,mode,target,endpoint,updated_at)
                    VALUES ('head:fxembed','media_only',2,'fxembed','timeline',%s,'fxembed-v2-profile-media',now()-interval '1 hour')""",
                                ("other" if case == "foreign" else "folio",))
                self.db.execute("UPDATE targets SET state='waiting',last_success=now()-interval '2 hours',next_sync=now()")
                jobs.schedule(self.db, maintenance=False)
                if case == "different":
                    first[-1] = "40"
                if case == "shorter":
                    first = first[:6]
                if case == "swapped":
                    first[0], first[1] = first[1], first[0]
                self.recent_page(first, "x")
                if case == "moved":
                    self.db.execute("UPDATE targets SET head_ids=ARRAY['18']")
                if case in ("gap", "ticket-cycle"):
                    self.recent_page([], "y")
                    self.recent_page([], "x" if case == "ticket-cycle" else "z")
                else:
                    self.transport.return_value = {"results": [], "partial": case == "partial"}
                    self.run_lease(self.take())
                row = self.db.execute("""SELECT j.state,j.payload->>'headRoute' AS route,p.state coverage
                    FROM jobs j LEFT JOIN source_progress p ON p.scope=j.dedupe_key||':fxembed'
                    WHERE j.job_type='timeline' AND j.dedupe_key<>'head'""").fetchone()
                if case in ("gap", "end"):
                    self.assertEqual(row, {"state": "succeeded", "route": "replies", "coverage": "recent_scan"})
                    self.assertIsNone(jobs.claim(self.db, lane="source"))
                else:
                    self.assertEqual(row["state"], "ready")
                    self.assertIsNone(row["coverage"])

    def test_exact_archived_head_can_confirm_a_verified_empty_peer_tail(self):
        for route in ("statuses", "replies"):
            for case in ("end", "gap", "live", "partial", "changed", "extra", "reordered", "cycle",
                         "replayed", "moved", "stale", "missing", "same"):
                with self.subTest(route=route, case=case), self.db.transaction(force_rollback=True):
                    if case == "same":
                        self.recent_head(route)
                    else:
                        heads = {"media": ["12"], route: ["10", "11"]}
                        self.recent_head("media", listingHeads=heads, anchors=["12"], coverageCheck="media_only")
                        self.db.execute("UPDATE targets SET head_ids=ARRAY['12']")
                    if route == "statuses":
                        self.db.execute("""UPDATE targets SET capture_policy='{"reply":false}'""")
                    if case == "stale":
                        self.db.execute("UPDATE users SET fx_profile_checked_at=NULL")
                    first = {"changed": [10, 14], "extra": [13, 10, 11], "reordered": [11, 10]}.get(case, [10, 11])
                    self.recent_page(first, "x")
                    if case == "end":
                        self.transport.return_value = {"results": []}
                        self.run_lease(self.take())
                    else:
                        self.recent_page([], "y", partial=case == "partial")
                        if case == "moved":
                            self.db.execute("UPDATE targets SET head_ids=ARRAY['19']")
                        if case == "missing":
                            self.db.execute("""UPDATE jobs SET payload=payload #- '{pool,gapOrigin}'""")
                        if case != "live":
                            self.recent_page([], {"cycle": "x", "replayed": "y"}.get(case, "z"))
                    row = self.db.execute("""SELECT j.state,t.head_ids,p.state AS coverage,p.pages,p.endpoint
                        FROM targets t CROSS JOIN jobs j LEFT JOIN source_progress p ON p.scope='head:fxembed'
                        WHERE j.dedupe_key='head'""").fetchone()
                    if case in ("gap", "end", "same"):
                        self.assertEqual(row, {"state": "succeeded", "head_ids": ["10", "11"],
                            "coverage": "recent_scan", "pages": 2 if case == "end" else 3,
                            "endpoint": "fxembed-v2-profile-" + route})
                        self.assertIsNone(jobs.claim(self.db, lane="source"))
                    else:
                        self.assertEqual(row["state"], "ready")
                        self.assertIsNone(row["coverage"])

    def test_scheduled_pool_recovers_richer_increment_without_replaying_official_media(self):
        # The latest official run fell back to media; its head is not a
        # boundary for replies. Only a stored head on the restored tab counts.
        for change in ("ok", "stale", "no shared anchor", "moved", "wrong policy", "unverified"):
            with self.subTest(change=change), self.db.transaction(force_rollback=True):
                heads = {"media": ["12"], "replies": ["10", "11"]}
                self.recent_head("media", listingHeads=heads, anchors=["12"], coverageCheck="media_only")
                self.db.execute("UPDATE targets SET head_ids=ARRAY['12']")
                if change == "stale":
                    self.db.execute("UPDATE users SET fx_profile_checked_at=NULL")
                if change == "wrong policy":
                    self.db.execute("""UPDATE targets SET capture_policy='{"reply":false}'""")
                self.recent_page([15, 10, 12], "x", **({"partial": True} if change == "unverified" else {}))
                if change == "moved":
                    self.db.execute("UPDATE targets SET head_ids=ARRAY['19']")
                self.recent_page([13] if change == "no shared anchor" else [11], "y")
                if change != "ok":
                    self.assertIsNone(self.db.execute("SELECT FROM source_progress").fetchone())
                    continue
                row = self.db.execute("""SELECT t.head_ids,t.last_success IS NOT NULL AS done,
                    j.state, j.payload->>'headRoute' head, j.payload->'listingHeads'->'media' old,
                    p.state AS coverage,p.pages,p.endpoint
                    FROM targets t CROSS JOIN jobs j LEFT JOIN source_progress p ON p.scope='head:fxembed'
                    WHERE j.dedupe_key='head'""").fetchone()
                self.assertEqual(row, {"head_ids": ["15", "10", "12"], "done": True, "state": "succeeded",
                    "head": "replies", "old": ["12"], "coverage": "recent_scan", "pages": 2,
                    "endpoint": "fxembed-v2-profile-replies"})
                self.assertIsNone(jobs.claim(self.db, lane="source"))

    def gap_scan(self, pool, *, missing=(48,), second=None, change=None):
        head = [str(i) for i in range(50, 44, -1)]
        self.recent_head(anchors=head, listingHeads={"replies": head})
        self.db.execute("UPDATE targets SET head_ids=%s", (head,))
        ingest_page(self.db, {"posts": [
            {**POST, "id": str(i), "createdAt": f"2026-01-01T10:00:{i}Z"} for i in range(38, 51)
        ]})
        self.db.execute("UPDATE timeline_events SET first_observed_at=now()-interval '1 hour'")
        if change == "excluded":
            self.db.execute("INSERT INTO exclusions(post_id) VALUES ('48')")
        if change == "new":
            self.db.execute("UPDATE timeline_events SET first_observed_at=now() WHERE source_event_id='43'")
        if change == "stale":
            self.db.execute("UPDATE jobs SET payload=payload-'listingHeads' WHERE dedupe_key='head'")
        first = [51] + [i for i in range(50, 44, -1) if i not in missing]
        for ids, token in ((first, "x"), (second or [44, 43, 42, 41, 40, 39], "y")):
            if pool:
                self.recent_page(ids, token, **({"partial": True} if change == "partial" and token == "x" else {}))
            else:
                self.db.execute("UPDATE jobs SET run_after=now() WHERE dedupe_key='head'")
                self.transport.return_value = {
                    "results": [{**POST, "id": str(i)} for i in ids], "cursor": {"bottom": token},
                }
                task = jobs.claim(self.db, lane="source")
                self.assertIsNotNone(task)
                jobs.process(self.db, task)
        return self.db.execute("""SELECT j.state,j.payload,p.state AS coverage,p.pages FROM jobs j
          LEFT JOIN source_progress p ON p.scope='head:fxembed' WHERE j.dedupe_key='head'""").fetchone()

    def test_increment_crosses_one_missing_internal_post_with_a_verified_older_page(self):
        for pool in (False, True):
            with self.subTest(pool=pool), self.db.transaction(force_rollback=True):
                result = self.gap_scan(pool)
                self.assertEqual((result["state"], result["coverage"], result["pages"]),
                                 ("succeeded", "recent_scan", 2))
                self.assertEqual(result["payload"]["skippedAnchor"], "48")
                self.assertEqual(self.db.execute("SELECT availability FROM posts WHERE post_id='48'").fetchone(),
                                 {"availability": "available"})
                self.assertIsNotNone(self.db.execute("SELECT FROM posts WHERE post_id='51'").fetchone())
                self.assertEqual(self.db.execute("SELECT head_ids FROM targets").fetchone()["head_ids"],
                                 ["51", "50", "49", "47", "46", "45"])

    def test_unidentified_old_repost_needs_an_exact_previously_finished_second_page(self):
        for pool in (False, True):
            for case in ("match", "different", "wrong-owner", "stale", "partial", "new", "excluded",
                         "unverified", "reordered", "pinned", "disabled", "missing", "other-tab", "manual",
                         "unmatched", "cross-scope", "other-owner", "extra-page", "late-progress", "side-job"):
                with self.subTest(pool=pool, case=case), self.db.transaction(force_rollback=True):
                    head = list(map(str, range(50, 44, -1)))
                    second = list(map(str, range(44, 38, -1)))
                    old = {
                        "source": "fxembed", "scope": "prior", "handle": "folio", "userId": "9",
                        "anchorUserId": "8" if case == "wrong-owner" else "9", "recent": True,
                        "profileRoute": "media" if case == "other-tab" else "replies", "headRoute": "replies",
                        "listingHeads": {"replies": head}, "listedStatuses": True, "anchors": [],
                        "matchedAnchors": case != "unmatched",
                        "pageHistory": [jobs.digest(sorted(head)), jobs.digest(sorted(second))],
                    }
                    if case == "stale":
                        old["listingHeads"] = {"replies": ["990", *head[1:]]}
                    if case == "other-owner":
                        old["checkpointOwner"] = "8"
                    if case == "side-job":
                        old["coverageFollowup"] = True
                    if case == "extra-page":
                        old["pageHistory"].append(jobs.digest(["120"]))
                    queue(self.db, "timeline", "other" if case == "cross-scope" else "prior", old)
                    self.db.execute("""UPDATE jobs SET state='succeeded',updated_at=now()-interval '1 hour',
                        created_at=now()-interval '2 hours' WHERE dedupe_key IN ('other','prior')""")
                    self.db.execute("""INSERT INTO source_progress(scope,state,pages,provider,mode,target,endpoint,updated_at)
                        VALUES ('prior:fxembed',%s,2,'fxembed','timeline','folio','fxembed-v2-profile-replies',
                            now() + %s * interval '1 hour')""",
                        ("partial_scan" if case == "partial" else "recent_scan", 1 if case == "late-progress" else -1))
                    self.recent_head(anchors=head, listingHeads={"replies": head})
                    self.db.execute("UPDATE targets SET head_ids=%s", (head,))
                    if case == "disabled":
                        self.db.execute("""UPDATE targets SET capture_policy='{"repost":false}'""")
                    def post(pid, pinned=case == "pinned"):
                        sec = "30" if pinned and pid == "51" else pid
                        return {**POST, "id": pid, "createdAt": f"2026-01-01T10:00:{sec}Z"}

                    records = [post(pid) for pid in head + second if pid != "48"]
                    if case != "missing":
                        records.append({**post("48"), "author": {"id": "8"}, "kind": "repost", "owner": AUTHOR})
                    ingest_page(self.db, {"posts": records})
                    self.db.execute("UPDATE timeline_events SET first_observed_at=now()-interval '2 hours'")
                    if case == "new":
                        self.db.execute("UPDATE timeline_events SET first_observed_at=now() WHERE source_event_id='42'")
                    if case == "excluded":
                        self.db.execute("INSERT INTO exclusions(post_id) VALUES ('48')")
                    first = ["51", "50", "49", "47", "46", "45"]
                    if case == "reordered":
                        first[2:4] = reversed(first[2:4])
                    if case == "different":
                        second[-1] = "38"
                    for ids, token in ((first, "a"), (second, "b")):
                        self.db.execute("UPDATE jobs SET run_after=now() WHERE dedupe_key='head'")
                        self.transport.return_value = {
                            "results": list(map(post, ids)),
                            **({"poolPage": "p1." + token * 66} if pool else {"cursor": {"bottom": token}}),
                            **({"partial": True} if case == "unverified" and token == "b" else {}),
                        }
                        if case == "manual" and token == "b":
                            self.db.execute("""UPDATE jobs SET payload=payload||'{"forceNext":"single"}'
                                WHERE dedupe_key='head'""")
                        if pool:
                            self.run_lease(self.take())
                        else:
                            task = jobs.claim(self.db, lane="source")
                            if case == "manual":
                                self.assertNotIn("forceNext", task["payload"])
                            if case == "unverified" and token == "b":
                                with self.assertRaises(sources.SourceError) as error:
                                    jobs.process(self.db, task)
                                self.assertEqual(error.exception.code, "invalid_response")
                                jobs.handle_failure(self.db, task, error.exception)
                            else:
                                jobs.process(self.db, task)
                    row = self.db.execute("""SELECT j.state,p.state coverage,j.payload->>'skippedAnchor' AS skipped
                        FROM jobs j LEFT JOIN source_progress p ON p.scope='head:fxembed'
                        WHERE dedupe_key='head'""").fetchone()
                    if case in ("match", "manual"):
                        self.assertEqual(row, {"state": "succeeded", "coverage": "recent_scan", "skipped": "48"})
                        self.assertEqual(self.db.execute("SELECT availability FROM posts WHERE post_id='48'").fetchone(),
                                         {"availability": "available"})
                    else:
                        self.assertEqual(row["state"], "ready")
                        self.assertIsNone(row["skipped"])

    def test_increment_replaces_a_missing_newest_event_only_with_two_matching_walks(self):
        from datetime import datetime, timedelta, timezone

        def page(ids):
            return [{**POST, "id": str(i), "createdAt": (
                datetime(2026, 1, 1, 10, tzinfo=timezone.utc) +
                timedelta(seconds=(43 if case == "pin" and i == 51 else i))
            ).isoformat()} for i in ids]

        for case in ("pair", "different-head", "different-tail", "different-page", "partial",
                     "pin", "reordered", "new-older", "excluded", "expired", "review", "unrelated"):
            with self.subTest(case=case), self.db.transaction(force_rollback=True):
                old = [str(i) for i in range(50, 44, -1)]
                self.recent_head(anchors=old, listingHeads={"replies": old})
                self.db.execute("UPDATE targets SET head_ids=%s", (old,))
                ingest_page(self.db, {"posts": page(range(30, 51))})
                self.db.execute("UPDATE timeline_events SET first_observed_at=now()-interval '1 day'")
                first, second = [51, 49, 48, 47, 46, 45, 44, 43], [42, 41, 40, 39, 38, 37]
                for ids, ticket in ((first, "x"), (second, "y"), ([36, 35, 34, 33, 32, 31], "z")):
                    self.transport.return_value = {
                        "results": page(ids), "poolPage": "p1." + ticket * 66,
                        **({"partial": True} if case == "partial" and ticket == "x" else {}),
                    }
                    self.run_lease(self.take())
                self.assertEqual(self.db.execute("SELECT state FROM jobs WHERE dedupe_key='head'").fetchone(),
                                 {"state": "ready"})
                if case == "different-head":
                    first[0] = 52
                if case == "different-tail":
                    first[-1] = 30
                if case == "different-page":
                    second[-1] = 30
                if case == "new-older":
                    self.db.execute("UPDATE timeline_events SET first_observed_at=now() WHERE source_event_id='43'")
                if case == "reordered":
                    first[-2:] = [43, 44]
                if case == "excluded":
                    self.db.execute("INSERT INTO exclusions(post_id) VALUES ('50')")
                if case == "review":
                    self.db.execute("""UPDATE jobs SET payload=payload||'{"coverageCheck":"media_only"}'
                                       WHERE dedupe_key='head'""")
                if case in ("expired", "unrelated"):
                    field, value = ("until", "0") if case == "expired" else ("proof", '"other"')
                    self.db.execute("""UPDATE jobs SET payload=jsonb_set(payload,ARRAY['boundaryPair',%s],%s::jsonb)
                                       WHERE dedupe_key='head'""", (field, value))
                for ids, token in ((first, "first"), (second, "second")):
                    self.db.execute("UPDATE jobs SET run_after=now() WHERE dedupe_key='head'")
                    self.transport.return_value = {"results": page(ids), "cursor": {"bottom": token}}
                    jobs.process(self.db, jobs.claim(self.db, lane="source"))
                row = self.db.execute("""SELECT j.state,j.payload,p.state AS coverage,p.pages FROM jobs j
                  JOIN source_progress p ON p.scope='head:fxembed' WHERE j.dedupe_key='head'""").fetchone()
                if case == "pair":
                    self.assertEqual((row["state"], row["coverage"], row["pages"]),
                                     ("succeeded", "recent_scan", 2))
                    self.assertEqual(row["payload"]["skippedAnchor"], "50")
                else:
                    self.assertEqual(row["state"], "ready")
                    self.assertNotIn("skippedAnchor", row["payload"])
                self.assertNotIn("boundaryPair", row["payload"])
                self.assertNotIn("boundaryTail", row["payload"])
                self.assertEqual(self.db.execute("SELECT availability FROM posts WHERE post_id='50'").fetchone(),
                                 {"availability": "available"})

    def test_gap_needs_both_boundaries_and_an_independent_prior_page(self):
        cases = [{"missing": (50,)}, {"missing": (45,)}, {"missing": (48, 47)},
                 {"second": [44, 43]}, {"second": [44, 44, 42, 41, 40, 39]},
                 {"second": [50, 43, 42, 41, 40, 39]}, {"change": "new"},
                 {"change": "excluded"}, {"change": "stale"}]
        for pool in (False, True):
            for options in cases + ([{"change": "partial"}] if pool else []):
                with self.subTest(pool=pool, options=options), self.db.transaction(force_rollback=True):
                    result = self.gap_scan(pool, **options)
                    self.assertNotEqual(result["state"], "succeeded")
                    self.assertNotIn("skippedAnchor", result["payload"])

    def test_verified_pool_head_combines_the_final_identity_check_with_the_writer_fence(self):
        if not jobs.Pipeline.is_supported():
            self.skipTest("libpq lacks pipelines")
        self.recent_head()
        self.recent_page([10, 11], "u")
        self.transport.return_value = {"results": [{**POST, "id": "12"}], "poolPage": "p1." + "y" * 66}
        task = self.take()
        with tempfile.TemporaryFile() as trace:
            self.db.pgconn.trace(trace.fileno())
            try:
                with self.db.pipeline():
                    self.run_lease(task)
            finally:
                self.db.pgconn.untrace()
            trace.seek(0)
            barriers = sum(b"\tReadyForQuery" in line or b"\tFlush" in line for line in trace)
        self.assertEqual(self.db.execute("SELECT state FROM jobs").fetchone()["state"], "succeeded")
        self.assertLessEqual(barriers, 5)

    def test_verified_recent_walk_matches_only_its_own_head_once(self):
        for route, first, second in (
            ("replies", (15, 10, 11), (12,)), ("replies", (10,), (11,)), ("statuses", (14, 10), (11,)),
        ):
            with self.subTest(route=route, first=first), self.db.transaction(force_rollback=True):
                self.recent_head(route)
                if route == "statuses":
                    self.db.execute("""UPDATE targets SET capture_policy='{"reply":false}'""")
                self.recent_page(first, "x")
                self.assertEqual(self.db.execute("SELECT head_ids FROM targets").fetchone()["head_ids"], ["10", "11"])
                self.assertIsNone(self.db.execute("SELECT 1 FROM source_progress").fetchone())
                self.recent_page(second, "y")
                row = self.db.execute("""SELECT t.head_ids,t.last_success IS NOT NULL AS done,t.state AS target,
                       j.state,j.payload->'pool' ? 'next' AS ticket,p.state AS coverage,p.pages,p.cursor,p.endpoint
                       FROM targets t JOIN jobs j ON j.dedupe_key='head'
                       LEFT JOIN source_progress p ON p.scope='head:fxembed'""").fetchone()
                self.assertEqual(row, {"head_ids": list(map(str, first)), "done": True, "target": "waiting",
                                       "state": "succeeded", "ticket": False, "coverage": "recent_scan",
                                       "pages": 2, "cursor": None, "endpoint": "fxembed-v2-profile-" + route})

    def test_waiting_for_an_issuer_wakes_the_compatible_lane_only_after_commit(self):
        from contextlib import contextmanager, nullcontext
        from threading import Event

        from worker import queue_wakeup, source_registry

        for mode in ("profile", "reordered", "peer", "fresh", "lost", "cold"):
            configuration = [{"id": "official", "enabled": mode != "peer"}]
            if mode == "peer":
                configuration.append({"id": "north", "driver": "fxembed", "origin": "https://north.example.org"})
            installed = source_registry.validate({"version": 1, "sources": configuration})
            with (self.subTest(mode=mode), self.db.transaction(force_rollback=True),
                  patch.dict("os.environ", FXEMBED_MIRROR_ENABLED="1"),
                  patch.object(source_registry, "installed", return_value=installed),
                  patch.object(jobs, "connect", return_value=nullcontext(self.db)),
                  patch.object(jobs.queue_metrics, "track", return_value=nullcontext()),
                  patch.object(jobs, "monotonic", return_value=400.0),
                  patch.object(jobs, "pool_workers", return_value=1),
                  patch.object(jobs, "_pool_idle_until", 0),
                  patch.object(queue_wakeup, "_deadlines", {}),
                  patch.object(queue_wakeup, "monotonic", return_value=400.0)):
                self.recent_head()
                if mode != "fresh":
                    self.db.execute("UPDATE users SET fx_profile_checked_at=NULL WHERE user_id='9'")
                self.recent_page((11, 10) if mode == "reordered" else (10, 11), "x")
                lease = self.take()
                stop = Event()
                self.assertIsNone(jobs._take_pool_job(stop))  # another claimant cached a miss
                generation = queue_wakeup.generation()

                @contextmanager
                def commit(db):
                    with db.transaction():
                        yield
                        self.assertFalse(queue_wakeup._deadlines)
                        if mode == "lost":
                            raise jobs.LostLease()

                self.transport.return_value = {"results": [{**POST, "id": "12"}], "poolPage": "p1." + "y" * 66}
                with (patch.object(jobs, "_take_job", return_value=(lease, None)),
                      patch.object(jobs, "_page_pipeline", side_effect=commit)):
                    self.assertTrue(jobs.tick(lane="pool", stopped=stop))
                self.assertEqual(queue_wakeup.generation(), generation)
                if mode == "cold":
                    self.db.execute("""INSERT INTO provider_cooldowns(provider,retry_at)
                                       VALUES ('fxembed', now()+interval '1 hour')""")
                # A local hint cannot override cooldowns, rewrite a ticket or re-read the pool.
                expected = mode not in ("fresh", "lost")
                self.assertEqual(queue_wakeup.wait(generation, stop, 0, lane="source"), expected)
                self.assertFalse(queue_wakeup.wait(generation, stop, 0, lane="source"))
                self.assertFalse(queue_wakeup.wait(generation, stop, 0, lane="pool"))
                with patch.object(jobs, "claim", wraps=jobs.claim) as read:
                    self.assertIsNone(jobs._take_pool_job(stop))
                    read.assert_not_called()
                owner = jobs.claim(self.db, lane="source")
                if expected and mode != "cold":
                    self.assertEqual(owner["job_id"], lease["job_id"])
                    self.assertEqual("awaitProfile" in owner["payload"]["pool"], mode != "reordered")
                else:
                    self.assertIsNone(owner)

    def test_pending_daily_profile_uses_the_profile_capability_without_a_third_listing(self):
        from worker import source_registry

        for mode in ("direct", "peer", "pool"):
            with self.subTest(mode=mode), self.db.transaction(force_rollback=True):
                config = [{"id": "official", "enabled": mode == "direct", "operations": ["profile"]},
                          {"id": "pool", "operations": ["profile", "replies"] if mode == "pool" else ["replies"]}]
                if mode == "peer":
                    config.append({"id": "north", "driver": "fxembed", "origin": "https://north.example.org",
                                   "operations": ["profile"]})
                self.transport.reset_mock()
                with (patch.dict("os.environ", FXEMBED_MIRROR_ENABLED="1"),
                      patch.object(source_registry, "installed",
                                   return_value=source_registry.validate({"version": 1, "sources": config}))):
                    self.recent_head()
                    self.db.execute("UPDATE users SET fx_profile_checked_at=NULL WHERE user_id='9'")
                    self.recent_page((10, 11), "x")
                    self.recent_page((12,), "y")
                    self.transport.return_value = {"user": {**AUTHOR, "name": "current"}}
                    if mode == "pool":
                        self.assertIsNone(jobs.claim(self.db, lane="source"))
                        self.run_lease(self.take())
                    else:
                        self.assertIsNone(jobs.claim(self.db, lane="pool"))
                        job = jobs.claim(self.db, lane="source")
                        self.assertIsNotNone(job)
                        jobs.process(self.db, job)
                    self.assertEqual(self.transport.call_count, 3)
                    url = self.transport.call_args.args[0]
                    expected = source_registry.source({"pool": "pool", "direct": "official", "peer": "north"}[mode])
                    self.assertEqual(url, expected.origin + "/2/profile/id:9")
                    self.assertNotIn("pool_page", self.transport.call_args.args[1])
                    result = self.db.execute("""SELECT j.state, p.state AS coverage, p.pages,
                            u.fx_profile_checked_at IS NOT NULL AS fresh, j.payload->'pool'?'next' AS unspent
                            FROM jobs j CROSS JOIN source_progress p CROSS JOIN targets t JOIN users u
                            ON u.user_id=t.user_id WHERE j.dedupe_key='head'""").fetchone()
                    self.assertEqual(result, {"state": "succeeded", "coverage": "recent_scan", "pages": 2,
                                              "fresh": True, "unspent": False})

    def test_profile_only_turn_rechecks_permission_expiry_and_proof_without_looping(self):
        from worker import source_registry

        for change in ("expired", "protected", "owner", "policy", "stale", "disconnected",
                       "cooldown", "mismatch", "fresh", "midflight", "quota", "server", "refused", "locked_in_flight"):
            with self.subTest(change=change), self.db.transaction(force_rollback=True):
                config = source_registry.validate({"version": 1, "sources": [
                    {"id": "official", "enabled": False}, {"id": "pool", "operations": ["profile", "replies"]},
                ]})
                with (patch.object(source_registry, "installed", return_value=config),
                      patch.dict("os.environ", FXEMBED_MIRROR_ENABLED="0")):
                    self.transport.reset_mock(side_effect=True)
                    self.recent_head()
                    self.db.execute("UPDATE users SET fx_profile_checked_at=NULL WHERE user_id='9'")
                    self.recent_page((10, 11), "x")
                    self.recent_page((12,), "y")
                    if change == "cooldown":
                        self.db.execute("""INSERT INTO provider_cooldowns(provider,retry_at)
                                           VALUES ('fxembed_pool:profile', now()+interval '10 minutes')""")
                        self.assertIsNone(jobs.claim(self.db, lane="pool"))
                        self.db.execute("DELETE FROM provider_cooldowns")
                    self.db.execute("""INSERT INTO provider_cooldowns(provider,retry_at)
                                       VALUES ('fxembed_pool:replies', now()+interval '10 minutes')""")
                    if change == "expired":
                        self.db.execute("""UPDATE jobs SET payload=jsonb_set(payload,'{pool,awaitHead}','1')""")
                    job = self.take()
                    if change == "protected":
                        self.db.execute("INSERT INTO protected_authors(user_id,handle) VALUES ('9','folio')")
                    if change == "owner":
                        self.db.execute("UPDATE targets SET user_id='7' WHERE handle='folio'")
                    if change == "policy":
                        self.db.execute("""UPDATE targets SET capture_policy='{"repost":false}'""")
                    if change == "fresh":
                        self.db.execute("UPDATE users SET fx_profile_checked_at=now() WHERE user_id='9'")
                    if change == "stale":
                        self.db.execute("UPDATE jobs SET lease_token=lease_token+1 WHERE dedupe_key='head'")

                    def response(*args):
                        if change == "midflight":
                            self.db.execute("""UPDATE targets SET head_ids=ARRAY['14'] WHERE handle='folio'""")
                        if change == "locked_in_flight":
                            self.db.execute("INSERT INTO protected_authors(user_id,handle) VALUES ('9','folio')")
                        if change == "disconnected":
                            raise ConnectionResetError()
                        if change == "server":
                            raise UpstreamError(502)
                        if change == "refused":
                            raise UpstreamError(403)
                        if change == "quota":
                            raise UpstreamError(429, 65)
                        return {"user": {**AUTHOR, "id": "7" if change == "mismatch" else "9"}}

                    self.transport.reset_mock()
                    self.transport.side_effect = response
                    try:
                        self.run_lease(job)
                    except jobs.LostLease:
                        self.assertEqual(change, "stale")
                    except (UpstreamError, sources.SourceError, OSError) as error:
                        jobs.handle_failure(self.db, job, error)
                    self.assertLessEqual(self.transport.call_count, 1)
                    if change in ("expired", "protected", "owner", "policy", "fresh"):
                        self.transport.assert_not_called()
                    saved = self.db.execute("""SELECT j.state,j.last_error_code,j.payload->'pool'?'next' AS ticket,
                            t.state AS account,t.last_success IS NOT NULL AS synced FROM jobs j CROSS JOIN targets t
                            WHERE j.dedupe_key='head'""").fetchone()
                    self.assertEqual(saved["synced"], change in ("fresh", "cooldown"))
                    if change in ("fresh", "cooldown"):
                        self.assertEqual(saved["state"], "succeeded")
                    elif change == "stale":
                        self.assertEqual(saved["state"], "leased")
                    elif change == "quota":
                        self.assertEqual(saved["state"], "ready")
                        self.assertTrue(saved["ticket"])
                    else:
                        self.assertEqual(saved["state"], "paused")
                        if change in ("protected", "locked_in_flight"):
                            self.assertEqual(saved["account"], "paused")
                        elif change == "owner":
                            self.assertEqual(saved["account"], "syncing")
                        else:
                            self.assertNotEqual(saved["account"], "syncing")
                        self.assertFalse(self.db.execute("SELECT 1 FROM source_progress").fetchone())
                    self.assertIsNone(jobs.claim(self.db, lane="pool"))
                    if change == "quota":
                        self.db.execute("DELETE FROM provider_cooldowns")
                        self.transport.side_effect = None
                        self.transport.return_value = {"user": {**AUTHOR, "id": "9"}}
                        self.run_lease(self.take())
                        self.assertEqual(self.transport.call_count, 2)
                        self.assertEqual(self.db.execute("SELECT state FROM jobs WHERE dedupe_key='head'")
                                         .fetchone()["state"], "succeeded")

    def test_bound_refresh_uses_an_open_profile_route_even_when_the_direct_reader_is_cooling(self):
        self.recent_head()
        self.db.execute("UPDATE users SET fx_profile_checked_at=NULL WHERE user_id='9'")
        self.recent_page((10, 11), "x")
        self.recent_page((12,), "y")
        self.db.execute("""INSERT INTO provider_cooldowns(provider,retry_at)
                           VALUES ('fxembed', now()+interval '5 minutes'),
                                  ('fxembed_pool:profile', now()+interval '1 minute')""")
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.db.execute("DELETE FROM provider_cooldowns WHERE provider='fxembed_pool:profile'")
        self.transport.return_value = {"user": {**AUTHOR, "name": "verified"}}
        self.run_lease(self.take())
        self.assertEqual(self.transport.call_count, 3)
        self.assertEqual(self.transport.call_args.args[0], pool_client.ORIGIN + "/2/profile/id:9")
        self.assertEqual(self.db.execute("SELECT state FROM jobs WHERE dedupe_key='head'").fetchone()["state"],
                         "succeeded")

    def test_parked_pair_without_a_compatible_issuer_does_not_strand_the_timer(self):
        from worker import source_registry

        for mode in ("changed", "no_profile", "manual"):
            settings = source_registry.validate({"version": 1, "sources": [
                {"id": "official", "enabled": False},
                {"id": "pool", "operations": ["replies"] if mode == "no_profile" else ["profile", "replies"]},
            ]})
            with (self.subTest(mode=mode), self.db.transaction(force_rollback=True),
                  patch.object(source_registry, "installed", return_value=settings),
                  patch.dict("os.environ", FXEMBED_MIRROR_ENABLED="0")):
                self.transport.reset_mock()
                self.recent_head()
                if mode == "manual":
                    self.db.execute("""UPDATE targets SET capture_policy='{"scheduled":false}'""")
                self.db.execute("UPDATE users SET fx_profile_checked_at=NULL WHERE user_id='9'")
                self.recent_page((10, 11) if mode == "no_profile" else (11, 10), "x")
                self.recent_page((12,), "y")
                self.assertIsNone(jobs.claim(self.db, lane="source"))
                self.assertIsNone(jobs.claim(self.db, lane="pool"))
                self.assertEqual(self.transport.call_count, 2)
                row = self.db.execute("""SELECT j.state,j.payload->'pool'?'next' AS ticket,
                    t.state AS owner,t.last_success IS NOT NULL AS success,t.next_sync>now() AS later
                    FROM jobs j CROSS JOIN targets t WHERE j.dedupe_key='head'""").fetchone()
                self.assertEqual(row, {"state": "paused", "ticket": True,
                                       "owner": "paused" if mode == "manual" else "waiting",
                                       "success": False, "later": True})

    def test_unchanged_verified_pair_before_daily_profile_avoids_an_extra_walk(self):
        self.recent_head()
        self.db.execute("UPDATE users SET fx_profile_checked_at=now()-interval '2 days' WHERE user_id='9'")
        self.recent_page((10, 11), "x")
        self.recent_page((12,), "y")
        pending = self.db.execute("SELECT state, payload->'pool' AS proof FROM jobs WHERE dedupe_key='head'").fetchone()
        self.assertEqual(pending["state"], "ready")
        self.assertTrue(pending["proof"]["standby"])
        self.assertFalse(self.db.execute("SELECT 1 FROM source_progress").fetchone())
        self.transport.side_effect = [{"user": {**AUTHOR, "name": "current"}},
                                      {"results": [POST], "cursor": {"bottom": "should-not-read"}}]
        task = jobs.claim(self.db, lane="source")
        with self.db.transaction(), self.db.pipeline():
            jobs.process(self.db, task, early_profile=True)
        self.assertEqual(self.transport.call_count, 3)
        self.assertTrue(self.transport.call_args.args[0].endswith("/profile/id:9"))
        row = self.db.execute("""SELECT j.state,j.payload->'pool'->>'outcome' AS outcome,
                     j.payload->'pool' ? 'next' AS ticket, p.state AS coverage, p.pages, p.cursor,
                     t.state AS target,t.last_success IS NOT NULL AS done, u.fx_profile_checked_at=now() AS fresh
                FROM jobs j CROSS JOIN source_progress p CROSS JOIN targets t
                JOIN users u ON u.user_id=t.user_id WHERE j.dedupe_key='head'""").fetchone()
        self.assertEqual(row, {"state": "succeeded", "outcome": "recent_scan", "ticket": False,
                               "coverage": "recent_scan", "pages": 2, "cursor": None,
                               "target": "waiting", "done": True, "fresh": True})

    def test_awaited_profile_can_only_complete_the_unchanged_pending_run(self):
        for change in ("expired", "policy", "checkpoint", "anchor", "page", "failed", "protection", "owner", "lease"):
            with self.subTest(change=change), self.db.transaction(force_rollback=True):
                self.transport.reset_mock(side_effect=True)
                self.recent_head()
                self.db.execute("UPDATE users SET fx_profile_checked_at=NULL WHERE user_id='9'")
                self.recent_page((10, 11), "x")
                self.recent_page((12,), "y")
                task = jobs.claim(self.db, lane="source")
                saved = task["payload"]["pool"]
                self.assertIn("awaitProfile", saved)
                if change == "page":
                    saved["seen"][0] = "different"

                def profile(*args, change=change):
                    # Simulate updates while the original request was outside the fence.
                    if change == "policy":
                        self.db.execute("""UPDATE targets SET capture_policy='{"repost":false}'""")
                    if change == "checkpoint":
                        self.db.execute("""INSERT INTO source_progress(scope,state,cursor,pages)
                                           VALUES ('head:fxembed','in_progress','unrelated',1)""")
                    if change == "anchor":
                        self.db.execute("UPDATE targets SET head_ids=ARRAY['14']")
                    if change == "protection":
                        self.db.execute("INSERT INTO protected_authors(user_id,handle) VALUES ('9','folio')")
                    if change == "owner":
                        self.db.execute("UPDATE targets SET user_id='7' WHERE handle='folio'")
                    if change == "lease":
                        self.db.execute("UPDATE jobs SET lease_token=lease_token+1")
                    if change == "failed":
                        raise UpstreamError(503)
                    return AUTHOR

                clock = saved["awaitHead"] + (1 if change == "expired" else -1)
                with (patch.object(jobs.sources, "refresh_profile", side_effect=profile) as refresh,
                      patch.object(jobs, "anchored_page", side_effect=OSError("normal walk")),
                      patch("worker.pool_transfer.time", return_value=clock)):
                    expected = {"lease": jobs.LostLease, "protection": sources.SourceError,
                                "owner": sources.SourceError}.get(change, OSError)
                    if change == "checkpoint":
                        jobs.process(self.db, task)
                        self.assertEqual(self.db.execute("SELECT state FROM jobs WHERE dedupe_key='head'").fetchone()["state"], "ready")
                    else:
                        with self.assertRaises(expected):
                            jobs.process(self.db, task)
                    refresh.assert_called_once()
                self.assertFalse(self.db.execute("SELECT FROM jobs WHERE state='succeeded'").fetchone())
                self.assertFalse(self.db.execute("SELECT FROM source_progress WHERE state='recent_scan'").fetchone())
                if change == "checkpoint":
                    self.assertEqual(self.db.execute("SELECT cursor FROM source_progress").fetchone()["cursor"], "unrelated")

    def test_new_or_reordered_peer_content_cannot_issue_an_unchanged_profile_receipt(self):
        for first in ((11, 10), (13, 10, 11), (10,)):
            with self.subTest(first=first), self.db.transaction(force_rollback=True):
                self.recent_head()
                self.db.execute("UPDATE users SET fx_profile_checked_at=NULL WHERE user_id='9'")
                self.recent_page(first, "x")
                self.recent_page((12,), "y")
                row = self.db.execute("SELECT payload->'pool' AS saved,state FROM jobs WHERE dedupe_key='head'").fetchone()
                self.assertNotIn("awaitProfile", row["saved"])
                self.assertEqual(row["state"], "ready")

    def test_incremental_proof_rejects_stale_or_replayed_data(self):
        for case in ("same page", "same ticket", "unverified", "missed anchor", "stale profile", "checkpoint",
                     "other listing", "orphan", "moved", "coverage"):
            with self.subTest(case=case), self.db.transaction(force_rollback=True):
                self.recent_head("media" if case == "other listing" else "replies",
                                 **({"coverageCheck": "media_only"} if case == "coverage" else {}))
                if case == "stale profile":
                    self.db.execute("UPDATE users SET fx_profile_checked_at=NULL")
                first = (10, 12) if case == "missed anchor" else (10, 11)
                self.recent_page(first, "x", **({"cursor": "anonymous"} if case == "unverified" else {}))
                if case == "moved":
                    self.db.execute("UPDATE targets SET head_ids=ARRAY['16']")
                elif case == "checkpoint":
                    self.db.execute("""INSERT INTO source_progress(scope,state,cursor,pages)
                                       VALUES ('head:fxembed','in_progress','prior',1)""")
                elif case == "orphan":
                    self.db.execute("UPDATE jobs SET payload=payload-'anchorUserId'")
                self.recent_page(first if case == "same page" else (12,), "x" if case == "same ticket" else "y")
                self.assertEqual(self.db.execute("SELECT state FROM jobs WHERE dedupe_key='head'").fetchone()["state"],
                                 "ready")
                self.assertIsNone(self.db.execute("SELECT last_success FROM targets").fetchone()["last_success"])
                self.assertIsNone(self.db.execute("SELECT 1 FROM source_progress WHERE state='recent_scan'").fetchone())

    def pool_before_progress(self, first=(10, 11), second=(12,), *, primary=(10, 11), stale=False,
                             partial_tail=False, tail_token=None, **kwargs):
        # The old run only collected media. This timer must still check the
        # direct head, even if the pool has already read two archived pages.
        self.transport.reset_mock()
        self.recent_head(coverageCheck="media_only")
        self.recent_page(first, "x", **kwargs)
        if second is None:
            self.transport.return_value = {"results": [],"partial":partial_tail}
            self.run_lease(self.take())
        else:
            self.recent_page(second, "y", partial=partial_tail)
            if tail_token is not None:
                self.recent_page([], tail_token)
        if stale:
            self.db.execute("""UPDATE jobs SET payload=jsonb_set(payload,'{pool,awaitHead}','1')""")
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.assertIsNone(self.db.execute("SELECT FROM source_progress").fetchone())
        self.transport.return_value = {
            "results": [{**POST, "id": str(i)} for i in primary], "cursor": {"bottom": "direct-only"},
        }
        jobs.process(self.db, jobs.claim(self.db, lane="source"))
        self.assertEqual(self.transport.call_count, 3 + int(tail_token is not None))
        return self.db.execute("""SELECT j.state,j.payload->'pool' ? 'next' AS ticket,
            p.cursor,p.pages,p.state AS coverage,t.last_success IS NOT NULL AS done
            FROM jobs j CROSS JOIN targets t CROSS JOIN source_progress p
            WHERE j.dedupe_key='head'""").fetchone()

    def test_verified_terminal_peer_before_direct_head_requires_exact_same_first_page(self):
        for case in ({}, {"partial": True}, {"partial_tail": True}, {"stale": True},
                     {"primary": [13, 10, 11]}, {"first": [10, 12]}):
            with self.subTest(case=case), self.db.transaction(force_rollback=True):
                row=self.pool_before_progress(second=None,**case)
                self.assertEqual(row["done"],not case)
                self.assertEqual(row["coverage"],"in_progress" if case else "recent_scan")
                self.assertEqual(row["cursor"],"direct-only")
                self.assertFalse(row["ticket"])

    def test_exact_peer_head_survives_a_verified_gap_but_not_a_replayed_ticket(self):
        for token, options in (("z", {}), ("y", {}), ("x", {}), ("z", {"partial_tail": True}),
                               ("z", {"stale": True}), ("z", {"primary": [13, 10, 11]})):
            with self.subTest(token=token, options=options), self.db.transaction(force_rollback=True):
                row = self.pool_before_progress(second=(), tail_token=token, **options)
                confirmed = token == "z" and not options
                self.assertEqual(row["done"], confirmed)
                self.assertEqual(row["coverage"], "recent_scan" if confirmed else "in_progress")
                self.assertEqual(row["cursor"], "direct-only")
                self.assertFalse(row["ticket"])

    def test_peer_can_cover_only_a_matching_page_budget_checkpoint_on_a_history_walk(self):
        for case in ("matched", "mismatch", "partial", "live"):
            with self.subTest(case=case), self.db.transaction(force_rollback=True):
                history = [jobs.digest([str(n)]) for n in range(100, 124)]
                history.append(jobs.digest(["10", "11" if case != "mismatch" else "13"]))
                self.interrupted_recent("statuses", recent=False, backlog=case != "live",
                                        coverageReview={"source": "pool"}, recheckPartial=True,
                                        pageHistory=history, sweepsQueued=True, mediaSweepQueued=True)
                self.db.execute("UPDATE source_progress SET state='page_budget',pages=25")
                self.db.execute("UPDATE targets SET state='waiting',capture_policy='{}',head_ids=ARRAY['23']")
                self.recent_page([10, 11], "a", partial=case == "partial")
                self.recent_page([], "b")
                self.recent_page([], "c")
                row = self.db.execute("""SELECT j.state,p.state proof,p.cursor,t.head_ids,t.last_success
                    FROM jobs j CROSS JOIN source_progress p CROSS JOIN targets t WHERE j.dedupe_key='head'""").fetchone()
                self.assertEqual(row, {"state": "succeeded" if case == "matched" else "ready",
                                       "proof": "posts_only" if case == "matched" else "page_budget",
                                       "cursor": "issuer-only", "head_ids": ["23"], "last_success": None})

    def test_failed_anchored_one_page_cursor_gets_one_terminal_peer_review(self):
        for gap in (False, True):
            with self.subTest(gap=gap), self.db.transaction(force_rollback=True):
                self.check_terminal_review(gap)

    def check_terminal_review(self, gap):
        jid = self.failed_handoff(checkpoint=True)
        self.db.execute("""UPDATE jobs SET payload=(payload || '{"recent":true,"matchedAnchors":true,
                    "anchors":[],"listingHeads":{"replies":["10","11"]},"coverageCheck":"media_only",
                    "recheckPartial":false,"pool":{"uid":"9","route":"replies","pages":2,"added":0,
                         "paged":true,"listing":true,"outcome":"end"}}'::jsonb)
                    WHERE job_id=%s""",(jid,))
        self.db.execute("UPDATE source_progress SET pages=1")
        self.db.execute("UPDATE targets SET head_ids=ARRAY['10','11']")
        self.db.execute("""UPDATE queue_job_sources SET requests=2,added=0,measured_pages=2,
                            duplicate_posts=2,empty_pages=1 WHERE job_id=%s""",(jid,))
        if gap:
            self.db.execute("""UPDATE jobs SET payload=jsonb_set(payload,'{pool}',
                (payload->'pool')||'{"pages":3,"outcome":"replayed"}'::jsonb)""")
            self.db.execute("UPDATE queue_job_sources SET requests=3,measured_pages=3,saved_pages=3,empty_pages=2")
        for change in (
            "UPDATE source_progress SET pages=2",
            "UPDATE targets SET head_ids=ARRAY['12']",
            "UPDATE queue_job_sources SET empty_pages=0",
            "UPDATE queue_job_sources SET measured_pages=1",
            "UPDATE queue_job_sources SET excluded_posts=1",
            "UPDATE queue_job_sources SET last_at=now()",
            "UPDATE jobs SET payload=payload||'{\"matchedAnchors\":false}'::jsonb",
            "UPDATE jobs SET payload=payload||'{\"recheckedPool\":true}'::jsonb",
            "UPDATE jobs SET payload=payload||'{\"privateUid\":\"9\"}'::jsonb",
        ):
            with self.subTest(change=change), self.db.transaction(force_rollback=True):
                self.db.execute(change)
                self.assertEqual(jobs.public_recovery.reconcile_failed_listings(self.db).rowcount,0)
        self.assertEqual(jobs.public_recovery.reconcile_failed_listings(self.db).rowcount,1)
        self.assertEqual(jobs.public_recovery.reconcile_failed_listings(self.db).rowcount,0)
        self.recent_page([10,11],"a")
        self.transport.return_value={"results":[]}
        self.run_lease(self.take())
        outcome=self.db.execute("""SELECT j.state,p.state coverage,p.pages,p.cursor FROM jobs j
                 JOIN source_progress p ON p.scope='side:fxembed' WHERE j.job_id=%s""",(jid,)).fetchone()
        self.assertEqual(outcome,{"state":"succeeded","coverage":"recent_scan","pages":1,"cursor":"issuer-only"})

    def test_recent_pair_can_verify_an_anchored_issuer_after_two_failures_before_retry_escalation(self):
        jid = self.failed_handoff(checkpoint=True)
        self.db.execute("""UPDATE jobs SET attempts=2,max_attempts=5,payload=(payload-'backlog') ||
                     '{"recent":true,"matchedAnchors":true,"anchors":[],"listingHeads":{"replies":["10","11"]},
                       "coverageCheck":"media_only","recheckPartial":false,
                       "pool":{"uid":"9","route":"replies","pages":2,"added":0,
                            "paged":true,"listing":true,"outcome":"known"}}'::jsonb WHERE job_id=%s""", (jid,))
        self.db.execute("UPDATE targets SET state='syncing',head_ids=ARRAY['10','11']")
        self.db.execute("UPDATE source_progress SET state='in_progress',pages=1")
        self.db.execute("""UPDATE queue_job_sources SET requests=2,added=0,measured_pages=2,
                          duplicate_posts=3,last_at=now()-interval '90 seconds' WHERE job_id=%s""", (jid,))
        self.db.execute("""INSERT INTO queue_job_sources(job_id,source,requests,failed,limited,saved_pages,
                          added,last_at,last_route,last_status,last_ok)
                      VALUES (%s,'official',3,2,0,1,0,now()-interval '4 seconds','replies',500,false)""", (jid,))
        for change in (
            "UPDATE jobs SET attempts=1",
            "UPDATE source_progress SET pages=2",
            "UPDATE targets SET head_ids=ARRAY['12']",
            "UPDATE queue_job_sources SET failed=1 WHERE source='official'",
            "UPDATE queue_job_sources SET last_status=429 WHERE source='official'",
            "UPDATE queue_job_sources SET last_at=now()-interval '2 minutes' WHERE source='official'",
            "UPDATE queue_job_sources SET last_route='media' WHERE source='official'",
            "UPDATE queue_job_sources SET last_at=now()-interval '5 seconds' WHERE source='pool'",
            "UPDATE queue_job_sources SET excluded_posts=1 WHERE source='pool'",
            "UPDATE queue_job_sources SET measured_pages=1 WHERE source='pool'",
            "UPDATE jobs SET payload=payload||'{\"recheckedPool\":true}'::jsonb",
            "UPDATE jobs SET payload=payload||'{\"privateUid\":\"9\"}'::jsonb",
            "UPDATE jobs SET payload=payload||'{\"matchedAnchors\":false}'::jsonb",
            "UPDATE jobs SET payload=payload||'{\"backlog\":true}'::jsonb",
            "INSERT INTO provider_cooldowns VALUES ('fxembed_pool',now()+interval '5 minutes')",
        ):
            with self.subTest(change=change), self.db.transaction(force_rollback=True):
                self.db.execute(change)
                self.assertEqual(jobs.public_recovery.reconcile_failed_listings(self.db).rowcount, 0)
        before = self.db.execute("SELECT attempts,run_after FROM jobs WHERE job_id=%s", (jid,)).fetchone()
        self.assertEqual(jobs.public_recovery.reconcile_failed_listings(self.db).rowcount, 1)
        self.assertEqual(jobs.public_recovery.reconcile_failed_listings(self.db).rowcount, 0)
        self.assertEqual(self.db.execute("SELECT attempts,run_after FROM jobs WHERE job_id=%s", (jid,)).fetchone(), before)
        self.assertEqual(self.db.execute("SELECT state FROM source_progress").fetchone()["state"], "in_progress")
        self.recent_page([10, 11], "a")
        self.recent_page([12], "b")
        outcome = self.db.execute("""SELECT j.state,p.state coverage,p.pages,p.cursor FROM jobs j
                    JOIN source_progress p ON p.scope='side:fxembed' WHERE j.job_id=%s""", (jid,)).fetchone()
        self.assertEqual(outcome, {"state": "succeeded", "coverage": "recent_scan", "pages": 1, "cursor": "issuer-only"})

    def test_verified_legacy_probe_gets_one_bounded_review_only_on_its_own_stalled_route(self):
        self.interrupted_recent(
            pageHistory=[jobs.digest(["10", "11"])],
            pool={"uid": "9", "route": "replies", "listing": True},
            coverageReview={"source": "pool", "route": "replies", "outcome": "verified", "added": 0},
        )
        self.db.execute("UPDATE jobs SET attempts=2,last_error_code='http_500'")
        self.db.execute("UPDATE timeline_health SET level=3")
        self.db.execute("UPDATE source_progress SET updated_at=now()-interval '8 minutes'")
        self.db.execute("""INSERT INTO queue_job_sources(job_id,source,requests,failed,limited,saved_pages,
                        added,last_at,last_route,last_status,last_ok)
            SELECT job_id,'pool',1,0,0,0,0,now()-interval '12 minutes','replies',200,true FROM jobs""")
        for change in (
            "UPDATE queue_job_sources SET saved_pages=1",
            "UPDATE queue_job_sources SET last_ok=false",
            "UPDATE queue_job_sources SET last_at=now()",
            "UPDATE timeline_health SET level=1",
            "UPDATE jobs SET attempts=1",
            "UPDATE jobs SET last_error_code='http_403'",
            "UPDATE jobs SET payload=jsonb_set(payload,'{coverageReview,route}','\"statuses\"')",
            "UPDATE jobs SET payload=jsonb_set(payload,'{coverageReview,outcome}','\"empty\"')",
            "UPDATE jobs SET payload=jsonb_set(payload,'{pool,uid}','\"99\"')",
            "UPDATE jobs SET payload=payload||'{\"privateUid\":\"9\"}'::jsonb",
            "UPDATE jobs SET payload=payload||'{\"matchedAnchors\":false}'::jsonb",
            "UPDATE jobs SET payload=payload||'{\"recheckedPool\":true}'::jsonb",
        ):
            with self.subTest(change=change), self.db.transaction(force_rollback=True):
                self.db.execute(change)
                self.assertEqual(jobs.public_recovery.resume_legacy_listings(self.db).rowcount, 0)
        jobs.public_recovery.resume_legacy_listings(self.db)
        self.assertEqual(self.db.execute("SELECT payload->'pool'->>'verifyLimit' cap, attempts FROM jobs").fetchone(),
                         {"cap": "2", "attempts": 2})
        with self.db.transaction(force_rollback=True):
            self.recent_page([13], "x")
            self.recent_page([14], "y")
            jobs.public_recovery.resume_legacy_listings(self.db)
            self.assertIsNone(jobs.claim(self.db, lane="pool"))
            self.assertEqual(self.db.execute("SELECT state,cursor FROM source_progress").fetchone(),
                             {"state": "in_progress", "cursor": "issuer-only"})
        self.recent_page([10, 11], "x")
        self.recent_page([12], "y")
        self.assertEqual(self.db.execute("SELECT state,cursor FROM source_progress").fetchone(),
                         {"state": "recent_scan", "cursor": "issuer-only"})

    def test_stalled_pre_upgrade_pair_gets_one_review_not_automatic_credit(self):
        self.interrupted_recent(coverageCheck="media_only", recheckPartial=False,
                                pageHistory=[jobs.digest(["10", "11"])],
                                pool={"uid": "9", "route": "replies", "pages": 2, "added": 0,
                                      "listing": True, "paged": True, "outcome": "unconfirmed"})
        self.db.execute("UPDATE timeline_health SET level=3")
        self.db.execute("UPDATE source_progress SET updated_at=now()-interval '8 minutes'")
        self.db.execute("""INSERT INTO queue_job_sources(job_id,source,requests,failed,limited,saved_pages,
                        added,last_at,last_route,last_status,last_ok)
            SELECT job_id,'pool',2,0,0,2,0,now()-interval '12 minutes','replies',200,true FROM jobs""")
        for change in (
            "UPDATE queue_job_sources SET saved_pages=1",
            "UPDATE queue_job_sources SET last_ok=false",
            "UPDATE jobs SET payload=jsonb_set(payload,'{pool,outcome}','\"interrupted\"')",
            "UPDATE jobs SET payload=jsonb_set(payload,'{pool,outcome}','\"replayed\"')",
            "UPDATE jobs SET payload=jsonb_set(payload,'{pool,outcome}','\"known\"')",
            "UPDATE jobs SET payload=payload||'{\"recheckedPool\":true}'::jsonb",
            "UPDATE jobs SET payload=payload||'{\"matchedAnchors\":false}'::jsonb",
        ):
            with self.subTest(change=change), self.db.transaction(force_rollback=True):
                self.db.execute(change)
                jobs.public_recovery.resume_legacy_listings(self.db)
                self.assertIsNone(jobs.claim(self.db, lane="pool"))
        jobs.public_recovery.resume_legacy_listings(self.db)
        self.recent_page([10, 11], "x")
        self.assertIsNone(self.db.execute("SELECT last_success FROM targets").fetchone()["last_success"])
        self.recent_page([12], "y")
        self.assertEqual(self.db.execute("SELECT state,cursor FROM source_progress").fetchone(),
                         {"state": "recent_scan", "cursor": "issuer-only"})

    def test_increment_can_use_a_fresh_identical_peer_head_if_issuer_arrives_between_pages(self):
        for case in ("exact", "other event", "partial", "replay", "same ticket", "expired", "unverified first"):
            with self.subTest(case=case), self.db.transaction(force_rollback=True):
                self.transport.reset_mock()
                self.recent_head(coverageCheck="media_only")
                self.recent_page([10, 11], "x", partial=case == "unverified first")
                self.db.execute("""UPDATE jobs SET payload=payload#-'{pool,holdUntil}'""")
                if case == "expired":
                    self.db.execute("""UPDATE jobs SET payload=jsonb_set(payload,'{pool,headUntil}','1')""")
                self.transport.return_value = {
                    "results": [{**POST, "id": str(i)} for i in ([10, 11, 13] if case == "other event" else [10, 11])],
                    "cursor": {"bottom": "direct-only"},
                }
                jobs.process(self.db, jobs.claim(self.db, lane="source"))
                self.assertIsNone(self.db.execute("SELECT last_success FROM targets").fetchone()["last_success"])
                self.db.execute("UPDATE jobs SET run_after=now()")
                self.db.execute("""INSERT INTO timeline_health(source,route,pagination,retry_at)
                           VALUES ('official','replies',true,now()+interval '1 hour')""")
                self.recent_page([10, 11] if case == "replay" else [12],
                                 "x" if case == "same ticket" else "y", partial=case == "partial")
                self.assertEqual(self.transport.call_count, 3)
                row = self.db.execute("""SELECT j.state,p.state coverage,p.pages,p.cursor FROM jobs j
                      JOIN source_progress p ON p.scope='head:fxembed' WHERE j.dedupe_key='head'""").fetchone()
                self.assertEqual(row, {"state": "succeeded" if case == "exact" else "ready",
                                       "coverage": "recent_scan" if case == "exact" else "in_progress",
                                       "pages": 1, "cursor": "direct-only"})

    def test_verified_increment_also_finishes_when_direct_head_arrives_second(self):
        row = self.pool_before_progress()
        self.assertEqual(row, {"state": "succeeded", "ticket": False, "cursor": "direct-only",
                               "pages": 1, "coverage": "recent_scan", "done": True})

    def test_pool_first_proof_cannot_credit_a_gap_replay_or_changed_head(self):
        for case in ({"partial": True}, {"partial_tail": True}, {"second": [10, 11]}, {"stale": True},
                     {"primary": [10]}, {"primary": [13, 10, 11]}):
            with self.subTest(case=case), self.db.transaction(force_rollback=True):
                row = self.pool_before_progress(**case)
                self.assertEqual((row["state"], row["coverage"], row["done"]), ("ready", "in_progress", False))

    def test_yielded_known_pages_can_resume_on_their_own_ticket_if_direct_pagination_fails(self):
        row = self.pool_before_progress(primary=(10,))
        self.assertFalse(row["done"])
        self.db.execute("UPDATE jobs SET run_after=now()")
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.db.execute("""INSERT INTO timeline_health(source,route,pagination,retry_at)
                           VALUES ('official','replies',true,now()+interval '1 hour')""")
        self.recent_page([14], "z")
        self.assertEqual(self.transport.call_args.args[1]["pool_page"], "p1." + "y" * 66)
        self.assertEqual(self.db.execute("SELECT cursor FROM source_progress").fetchone()["cursor"], "direct-only")

    def test_incremental_supplement_stops_after_two_known_pages_without_ending_main_scan(self):
        from worker.ingest import ingest_page
        ingest_page(self.db, {"posts": [{"id": str(i), "author": {"id": "9"}} for i in (10, 11)]})
        self.db.execute("INSERT INTO targets(handle,user_id,source,state) VALUES ('folio','9','fxembed','syncing')")
        queue(self.db, "timeline", "recent", {
            "source": "fxembed", "handle": "folio", "anchorUserId": "9", "recent": True,
            "profileRoute": "statuses", "anchors": ["10", "11"], "scope": "recent",
            "coverageCheck": "media_only",
        })
        for i, token in [(10, "q"), (11, "n")]:
            self.transport.return_value = {"results": [{**POST, "id": str(i)}], "poolPage": "p1." + token * 66}
            self.run_lease(self.take())
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        primary = jobs.claim(self.db, lane="source")
        self.assertEqual(primary["payload"]["anchors"], ["10", "11"])
        self.assertTrue(primary["payload"]["pool"]["listing"])
        self.assertNotIn("next", primary["payload"]["pool"])
        self.assertEqual(self.transport.call_count, 2)

    def test_pool_failure_retains_only_its_own_ticket_and_hands_back_to_healthy_source(self):
        self.listing()
        continuation = self.take()
        continuation["_poolStage"] = "listing"
        jobs.handle_failure(self.db, continuation, UpstreamError(502))
        self.db.execute("UPDATE jobs SET run_after=now()")
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        primary = jobs.claim(self.db, lane="source")
        self.assertEqual(primary["payload"]["pool"]["next"], "p1." + "q" * 66)
        self.assertNotIn("holdUntil", primary["payload"]["pool"])

    def test_cooldown_or_expiry_lets_another_worker_resume_without_waiting_on_the_pool(self):
        self.listing()
        self.db.execute("UPDATE jobs SET run_after=now()")
        self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed_pool',now()+interval '15 minutes')")
        self.assertIsNotNone(jobs.claim(self.db, lane="source"))

    def test_enabled_pool_schedules_two_independent_readers(self):
        self.assertEqual(jobs.queue_lanes().count("pool"), 2)
        with patch("worker.pool_client.enabled", return_value=False):
            self.assertNotIn("pool", jobs.queue_lanes())

    def test_unsent_request_on_cooling_official_host_can_be_claimed_by_pool(self):
        queue(self.db, "status", "cold", {"source": "fxembed", "id": "10"})
        old = jobs.claim(self.db, lane="source")
        until = self.db.execute("""INSERT INTO provider_cooldowns VALUES ('fxembed',now()+interval '1 hour')
                                   RETURNING retry_at""").fetchone()["retry_at"]
        jobs.handle_failure(self.db, old, jobs.provider_limit.Waiting(until))
        fresh = self.take()
        self.assertEqual(fresh["job_id"], old["job_id"])
        self.assertEqual(fresh["attempts"], 1)
        self.db.execute("DELETE FROM provider_cooldowns")
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        with self.assertRaises(jobs.LostLease):
            jobs.release(self.db, old, "succeeded")

    def test_local_status_failure_hands_off_once_between_public_sources(self):
        with patch.dict("os.environ", {"FXEMBED_SECONDARY_ORIGIN": "https://mirror.example.org"}):
            queue(self.db, "status", "normal", {"source": "fxembed", "id": "71"})
            old = jobs.claim(self.db, lane="source")
            jobs.handle_failure(self.db, old, UpstreamError(500))
            self.assertIsNone(jobs.claim(self.db, lane="source"))
            active = jobs.claim(self.db, lane="mirror")
            self.assertIsNotNone(active)
            self.assertEqual(active["job_id"], old["job_id"])
            self.assertIsNone(jobs.claim(self.db, lane="pool"))
            with self.assertRaises(jobs.LostLease):
                jobs.handle_failure(self.db, old, UpstreamError(500))
            jobs.handle_failure(self.db, active, TimeoutError())
            self.assertIsNone(jobs.claim(self.db, lane="source"))
            self.assertIsNone(jobs.claim(self.db, lane="mirror"))
            last = self.take()
            self.assertEqual(last["job_id"], old["job_id"])
            self.db.execute("UPDATE jobs SET run_after=now()")
            self.assertIsNone(jobs.claim(self.db, lane="source"))
            self.assertIsNone(jobs.claim(self.db, lane="mirror"))

    def test_pool_must_not_take_over_a_500_with_an_embedded_refusal(self):
        queue(self.db, "status", "blocked", {"source": "fxembed", "id": "70"})
        old = jobs.claim(self.db, lane="source")
        error = UpstreamError(500)
        error.pool_blocked = True
        jobs.handle_failure(self.db, old, error)
        self.assertIsNone(jobs.claim(self.db, lane="pool"))

    def test_expired_interpage_priority_and_stopped_pool_do_not_strand_tasks(self):
        self.listing()
        self.db.execute("UPDATE jobs SET run_after=now()")
        with patch("worker.pool_client.enabled", return_value=False):
            with self.db.transaction(force_rollback=True):
                self.assertIsNotNone(jobs.claim(self.db, lane="source"))
        self.db.execute("""UPDATE jobs SET payload=jsonb_set(payload,'{pool,holdUntil}', '1'::jsonb)""")
        self.assertIsNotNone(jobs.claim(self.db, lane="source"))

    def test_server_wait_is_a_pool_cooldown_and_also_holds_same_job_on_other_sources(self):
        task = self.status()
        jobs.handle_failure(self.db, task, UpstreamError(429, 125))
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        queue(self.db, "status", "unrelated", {"source": "fxembed", "id": "15"})
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.assertEqual(jobs.claim(self.db, lane="source")["payload"]["id"], "15")
        self.assertTrue(self.db.execute(
            "select 1 from provider_cooldowns where provider='fxembed_pool' and retry_at>=now()+interval '125s'"
        ).fetchone())
