"""Explicit retries and one bounded scheduler check can reopen failed public probes."""

from unittest import TestCase
from unittest.mock import patch

from psycopg import sql
from psycopg.types.json import Jsonb

from worker import jobs
from worker.database import connect
from worker.ingest import queue
from worker.media import UpstreamError
from worker.retry_scope import retry_payload


class RetryScope(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.enterContext(patch("worker.pool_client.enabled", return_value=True))
        self.enterContext(patch.dict("os.environ", FXEMBED_SECONDARY_ORIGIN=""))

    def article_denied(self):
        self.db.execute(
            "INSERT INTO targets(handle,user_id,source,state) VALUES ('folio','9','fxembed','syncing')"
        )
        queue(
            self.db,
            "timeline",
            "inspect",
            {
                "source": "fxembed",
                "handle": "folio",
                "anchorUserId": "9",
                "profileRoute": "articles",
                "recoveryRoute": "articles",
                "backlog": True,
            },
        )
        job = jobs.claim(self.db, lane="source")
        denied = UpstreamError(403)
        denied.generic_forbidden = True
        jobs.handle_failure(self.db, job, denied)
        return job["job_id"]

    @patch.dict("os.environ", ARCHIVE_POOL_ARTICLES="1")
    def test_unexplained_article_denial_can_be_checked_by_enabled_pool(self):
        jid = self.article_denied()
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        other = jobs.claim(self.db, lane="pool")
        self.assertIsNotNone(other)
        self.assertEqual(other["job_id"], jid)
        self.assertEqual(other["last_error_code"], "source_check")

    @patch.dict("os.environ", ARCHIVE_POOL_ARTICLES="0")
    def test_disabled_articles_do_not_reserve_a_turn_for_a_missing_provider(self):
        self.article_denied()
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        state = self.db.execute("SELECT last_error_code FROM jobs WHERE dedupe_key='inspect'").fetchone()
        self.assertEqual(state["last_error_code"], "source_unconfirmed")

    def metric(self, route, status=503, ok=False):
        self.db.execute(
            """INSERT INTO queue_job_sources
           (job_id,source,requests,failed,limited,saved_pages,added,last_at,last_route,last_status,last_ok)
           VALUES (98,'pool',1,1,0,0,0,now(),%s,%s,%s)
           ON CONFLICT (job_id,source) DO UPDATE SET last_route=excluded.last_route,
              last_status=excluded.last_status,last_ok=excluded.last_ok""",
            (route, status, ok),
        )

    def retry(self, payload):
        query = sql.SQL("SELECT {} AS result FROM (SELECT 98 AS jid, %s::jsonb AS data) t").format(
            retry_payload(sql.SQL("t.data"), job_id=sql.SQL("t.jid"))
        )
        return self.db.execute(query, (Jsonb(payload),)).fetchone()["result"]

    def test_manually_reopened_probe_can_use_pool_only_once_then_release_official_lease(self):
        queue(self.db, "status", "failed", {"source": "fxembed", "id": "71", "pool": {"status": True}})
        self.metric("conversation")
        self.db.execute("""UPDATE queue_job_sources SET job_id=(SELECT job_id FROM jobs WHERE dedupe_key='failed')
                            WHERE job_id=98 AND source='pool'""")
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.db.execute(
            sql.SQL("UPDATE jobs j SET payload={} WHERE j.dedupe_key='failed'").format(
                retry_payload(sql.SQL("j.payload"))
            )
        )
        job = jobs.claim(self.db, lane="pool")
        self.assertIsNotNone(job)
        job["_poolLease"] = True
        jobs.handle_failure(self.db, job, UpstreamError(502))
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        primary = jobs.claim(self.db, lane="source")
        self.assertEqual(primary["job_id"], job["job_id"])
        self.assertEqual(primary["attempts"], 1)

    def test_clear_only_failed_phase_and_keep_earlier_profile(self):
        base = {"source": "fxembed", "handle": "folio", "capturePolicy": {"comments": False}}
        self.metric("profile")
        self.assertEqual(self.retry({**base, "pool": {"profile": True}}), base)
        self.metric("replies", None)
        payload = {**base, "pool": {"profile": True, "listing": True, "paged": True}}
        self.assertEqual(self.retry(payload), {**base, "pool": {"profile": True}})
        self.metric("status")
        post = {"source": "fxembed", "id": "71"}
        self.assertEqual(self.retry({**post, "pool": {"status": True}}), post)

    def test_failed_unpaged_article_probe_uses_same_listing_policy_as_dispatch(self):
        base = {"source": "fxembed", "handle": "folio"}
        self.db.execute("""INSERT INTO targets(handle,user_id,state,source,capture_policy)
                           VALUES ('folio','87','syncing','fxembed',
                           '{"original":false,"reply":false,"repost":false,"article":true}')""")
        probe = {**base, "pool": {"listing": True}}
        self.metric("statuses")
        self.assertEqual(self.retry(probe), probe)
        self.metric("articles")
        self.assertEqual(self.retry(probe), base)

    def test_unknown_success_scope_mismatch_or_refusal_remains_unchanged(self):
        payload = {"source": "fxembed", "id": "71", "pool": {"status": True}}
        self.assertEqual(self.retry(payload), payload)
        for status, ok in ((200, True), (401, False), (403, False), (404, False), (429, False)):
            self.metric("conversation", status, ok)
            self.assertEqual(self.retry(payload), payload)
        self.metric("profile")
        self.assertEqual(self.retry(payload), payload)
        self.metric("conversation")
        for flag in ("privateUid", "requiresLogin", "sourceRefused", "publicReview", "legacyForbiddenReview"):
            restricted = {**payload, flag: True}
            self.assertEqual(self.retry(restricted), restricted)

    def test_preserve_page_boundaries_successes_and_local_waits(self):
        self.metric("replies")
        for field in ("added", "pages", "next", "retryAt", "holdUntil", "seen", "unknown"):
            value = 4102444800 if field.endswith(("At", "Until")) else 1
            payload = {"source": "fxembed", "pool": {"listing": True, "paged": True, field: value}}
            self.assertEqual(self.retry(payload), payload)
        self.db.execute("UPDATE queue_job_sources SET saved_pages=1 WHERE job_id=98")
        saved = {"source": "fxembed", "pool": {"listing": True}}
        self.assertEqual(self.retry(saved), saved)

    def test_exact_live_interrupted_shapes_are_eligible_for_explicit_retry(self):
        self.db.execute("""INSERT INTO targets(handle,user_id,source,state,capture_policy)
            VALUES ('folio','9','fxembed','syncing','{"reply":false}')""")
        self.metric("statuses", 500)
        bare = {"source": "fxembed", "handle": "folio", "headRoute": "media", "anchorUserId": "9"}
        probe = {"paged": True, "listing": True, "outcome": "interrupted"}
        self.assertEqual(self.retry({**bare, "pool": probe}), bare)
        for variant in ({**probe, "outcome": "end"}, {**probe, "next": "cursor"}, {**probe, "pages": 1}):
            self.assertEqual(self.retry({**bare, "pool": variant})["pool"], variant)
        self.metric("conversation", 502)
        post = {"source": "fxembed", "id": "123"}
        self.assertEqual(self.retry({**post, "pool": {"status": True, "paged": True}}), post)

    def blocked(self, kind="timeline"):
        if kind == "timeline":
            self.db.execute("""INSERT INTO targets(handle,user_id,source,state,capture_policy,last_success)
               VALUES ('folio','9','fxembed','syncing','{"reply":false}', now()-interval '4 hours')""")
            data = {"handle": "folio", "userId": "9", "anchorUserId": "9", "headRoute": "media",
                    "recent": True, "coverageCheck": "media_only", "anchors": ["81"],
                    "pool": {"paged": True, "listing": True, "outcome": "interrupted"}}
            route = "statuses"
        else:
            data = {"id": "789", "pool": {"status": True, "paged": True}}
            route = "conversation"
        queue(self.db, kind, "head", {"source": "fxembed", "scope": "head", **data})
        job = jobs.claim(self.db, lane="source")
        self.metric(route, 500)
        self.db.execute("""UPDATE queue_job_sources SET job_id=%s,last_at=now()-interval '30 min'
                            WHERE job_id=98""", (job["job_id"],))
        self.db.execute("""UPDATE jobs SET attempts=8,max_attempts=12 WHERE job_id=%s""", (job["job_id"],))
        job.update(attempts=8, max_attempts=12)
        jobs.handle_failure(self.db, job, UpstreamError(500))
        self.assertEqual(self.db.execute("SELECT state FROM jobs WHERE dedupe_key='head'").fetchone()["state"], "ready")
        return self.db.execute("SELECT * FROM jobs WHERE dedupe_key='head'").fetchone()

    def test_one_second_opinion_after_two_failed_readers_never_renews_attempts(self):
        for kind in ("timeline", "status"):
            with self.subTest(kind=kind), self.db.transaction(force_rollback=True):
                old = self.blocked(kind)
                jobs.recover_scheduled_jobs(self.db)
                self.assertIsNone(jobs.claim(self.db, lane="source"))
                peer = jobs.claim(self.db, lane="pool")
                self.assertIsNotNone(peer)
                self.assertEqual(peer["job_id"], old["job_id"])
                self.assertNotIn("pool", peer["payload"])
                peer["_poolLease"] = True
                if kind == "timeline":
                    peer["_poolStage"] = "listing"
                jobs.handle_failure(self.db, peer, UpstreamError(503))
                self.db.execute("""UPDATE queue_job_sources SET last_status=503,failed=2,requests=2,last_at=now()""")
                jobs.recover_scheduled_jobs(self.db)
                later = self.db.execute("SELECT * FROM jobs WHERE dedupe_key='head'").fetchone()
                self.assertEqual(later["state"], "paused")
                self.assertTrue(later["payload"]["unreadExhausted"])
                self.assertEqual((later["attempts"], later["run_after"]), (8, old["run_after"]))
                self.assertEqual(later["last_error_code"], "http_500")
                if kind == "timeline":
                    self.assertEqual(later["payload"]["anchors"], ["81"])
                    target = self.db.execute("SELECT state,last_success<now()-interval '3 hours' AS kept,next_sync>now() AS sleeps FROM targets").fetchone()
                    self.assertEqual(target, {"state": "waiting", "kept": True, "sleeps": True})
                self.db.execute("UPDATE queue_job_sources SET last_at=now()-interval '20 minutes'")
                jobs.recover_scheduled_jobs(self.db)
                self.assertIsNone(jobs.claim(self.db, lane="pool"))

    def repeated_history(self):
        row = self.blocked()
        self.db.execute("""UPDATE jobs SET attempts=4,max_attempts=5,payload=payload||'{
                          "backlog":true,"listedStatuses":true,"profileRoute":"statuses","headRoute":"statuses",
                          "pageHistory":["archived"],"pool":{"uid":"9","route":"statuses","pages":45,
                          "paged":true,"listing":true,"outcome":"replayed","added":0}}'::jsonb""")
        self.db.execute("UPDATE targets SET state='waiting',next_sync=now()+interval '20 minutes'")
        self.db.execute("""INSERT INTO source_progress(scope,state,cursor,pages,provider,mode,target,endpoint,updated_at)
                        VALUES ('head:fxembed','page_budget','same-cursor',25,'fxembed','timeline','folio',
                                'fxembed-v2-profile-statuses',now()-interval '1 hour')""")
        self.db.execute("""UPDATE queue_job_sources SET last_ok=true,last_status=200,failed=0,requests=47,
                        measured_pages=47,saved_pages=47,duplicate_posts=844,empty_pages=2""")
        self.db.execute("""INSERT INTO queue_job_sources(job_id,source,requests,failed,limited,saved_pages,
                        added,last_at,last_route,last_status,last_ok)
                        VALUES (%s,'official',31,5,0,0,0,now(),'statuses',500,false)""", (row["job_id"],))

    def test_late_partial_marker_cannot_renew_a_spent_duplicate_walk(self):
        self.repeated_history()
        self.db.execute("""UPDATE jobs SET attempts=6, max_attempts=12, payload=payload||'{
            "sweepsQueued":true,"coverageCheck":"media_only","anchors":["81"]}'""")
        self.db.execute("""UPDATE source_progress SET state='partial_scan',pages=16,updated_at=now()-interval '16 minutes'""")
        self.db.execute("""UPDATE queue_job_sources SET failed=13,last_at=now() WHERE source='official'""")
        self.db.execute("""UPDATE queue_job_sources SET requests=45,measured_pages=45,saved_pages=45,
                         last_at=now()-interval '30 minutes' WHERE source='pool'""")
        for change in (
            "UPDATE source_progress SET state='in_progress'",
            "UPDATE source_progress SET updated_at=now()",
            "UPDATE jobs SET attempts=5",
            "UPDATE targets SET capture_policy=capture_policy||'{\"scheduled\":false}'",
            "UPDATE jobs SET payload=payload||'{\"forceNext\":\"single\"}'",
            "UPDATE jobs SET payload=payload-'sweepsQueued'",
            "UPDATE queue_job_sources SET failed=5 WHERE source='official'",
            "UPDATE queue_job_sources SET last_at=now()-interval '17 minutes' WHERE source='official'",
            "UPDATE queue_job_sources SET excluded_posts=1 WHERE source='pool'",
            "UPDATE queue_job_sources SET added=1 WHERE source='pool'",
            "UPDATE queue_job_sources SET limited=1 WHERE source='official'",
            "UPDATE queue_job_sources SET saved_pages=44,measured_pages=44,requests=44 WHERE source='pool'",
        ):
            with self.subTest(change=change), self.db.transaction(force_rollback=True):
                self.db.execute(change)
                jobs.recover_scheduled_jobs(self.db)
                self.assertEqual(self.db.execute("SELECT state FROM jobs WHERE dedupe_key='head'").fetchone()["state"], "ready")
        for _ in range(2):
            jobs.recover_scheduled_jobs(self.db)
        row = self.db.execute("""SELECT j.state,j.attempts,j.payload->'checkpointExhausted' closed,p.cursor,p.pages,
                t.next_sync=now()+interval '20 minutes' stable FROM jobs j CROSS JOIN targets t CROSS JOIN source_progress p
                WHERE j.dedupe_key='head'""").fetchone()
        self.assertEqual(row, {"state": "paused", "attempts": 6, "closed": True, "cursor": "same-cursor",
                              "pages": 16, "stable": True})

    def spent_increment(self):
        self.repeated_history()
        self.db.execute("""UPDATE jobs SET attempts=7,max_attempts=12,created_at=now()-interval '4 hours',
            payload=(payload-'coverageCheck')||'{"sweepsQueued":true,"matchedAnchors":false,
            "listingHeads":{"statuses":["91","89","88"]},"pool":{"uid":"9","route":"statuses","pages":3,
            "paged":true,"listing":true,"outcome":"known","added":1}}'""")
        self.db.execute("""UPDATE source_progress SET state='partial_scan',observed_until=now()-interval '5 hours'""")
        self.db.execute("""UPDATE queue_job_sources SET failed=7,last_at=now() WHERE source='official'""")
        self.db.execute("""UPDATE queue_job_sources SET requests=3,saved_pages=3,measured_pages=3,added=1,
            empty_pages=0,duplicate_posts=58,last_at=now()-interval '2 hours' WHERE source='pool'""")
        self.db.execute("""UPDATE targets SET last_success=now(),head_ids=ARRAY['94','91','89']""")
        queue(self.db, "timeline", "fresh", {
            "source": "fxembed", "handle": "folio", "scope": "fresh", "anchorUserId": "9", "userId": "9",
            "listedStatuses": True, "recent": True, "profileRoute": "statuses", "headRoute": "statuses",
            "listingHeads": {"statuses": ["94", "91", "89"]}, "anchors": [], "matchedAnchors": True,
        })
        self.db.execute("""UPDATE jobs SET state='succeeded',created_at=now()-interval '25 minutes'
                            WHERE dedupe_key='fresh'""")
        self.db.execute("""INSERT INTO source_progress(scope,state,pages,provider,mode,target,endpoint,
                            observed_from,observed_until)
                        VALUES ('fresh:fxembed','recent_scan',2,'fxembed','timeline','folio',
                            'fxembed-v2-profile-statuses',now()-interval '6 hours',now()-interval '1 hour')""")

    def test_full_later_walk_can_span_the_old_failure_without_resetting_its_timer(self):
        self.spent_increment()
        # A more recent independent walk began while this one was still
        # advancing. It finished after the old marker and reached the end.
        self.db.execute("""UPDATE source_progress SET observed_from=now()-interval '7 hours'
                           WHERE scope='head:fxembed'""")
        self.db.execute("""UPDATE jobs SET created_at=now()-interval '2 hours',
            payload=payload||'{"backlog":true,"deferredRoute":"statuses",
                                  "pageHistory":["different-one","different-two"]}'
            WHERE dedupe_key='fresh'""")
        self.db.execute("""UPDATE source_progress SET state='endpoint_exhausted',pages=31,
                           observed_from=now()-interval '8 hours'
                           WHERE scope='fresh:fxembed'""")
        self.db.execute("""INSERT INTO queue_job_sources(job_id,source,requests,failed,limited,saved_pages,
                               added,last_at,last_route,last_status,last_ok)
                           SELECT job_id,'official',38,7,0,0,0,now(),'statuses',200,true
                           FROM jobs WHERE dedupe_key='fresh'""")
        for change in (
            "UPDATE jobs SET created_at=now()-interval '6 hours' WHERE dedupe_key='fresh'",
            """UPDATE jobs SET state='leased',lease_owner='active',lease_until=now()+interval '2 minutes'
               WHERE dedupe_key='head'""",
            "UPDATE jobs SET state='ready' WHERE dedupe_key='fresh'",
            "UPDATE jobs SET last_error_code='http_429' WHERE dedupe_key='head'",
            """UPDATE jobs SET payload=payload||'{"readerIssuer":"different"}' WHERE dedupe_key='fresh'""",
            """UPDATE jobs SET payload=payload||'{"profileRoute":"replies"}' WHERE dedupe_key='fresh'""",
            """UPDATE jobs SET payload=payload||'{"deferredRoute":"media"}' WHERE dedupe_key='fresh'""",
            """UPDATE jobs SET payload=payload||'{"privateUid":"9"}' WHERE dedupe_key='fresh'""",
            """UPDATE jobs SET payload=payload||'{"anchorUserId":"10"}' WHERE dedupe_key='fresh'""",
            """UPDATE jobs SET payload=payload||'{"listingHeads":{"statuses":["94","91","91"]}}'
               WHERE dedupe_key='fresh'""",
            "UPDATE source_progress SET cursor='later' WHERE scope='fresh:fxembed'",
            "UPDATE source_progress SET pages=24 WHERE scope='fresh:fxembed'",
            "UPDATE source_progress SET state='partial_scan' WHERE scope='fresh:fxembed'",
            "UPDATE source_progress SET state='recent_scan' WHERE scope='fresh:fxembed'",
            "UPDATE source_progress SET updated_at=now()-interval '90 minutes' WHERE scope='fresh:fxembed'",
            "UPDATE source_progress SET observed_from=now()-interval '6 hours' WHERE scope='fresh:fxembed'",
            "UPDATE source_progress SET observed_until=now()-interval '6 hours' WHERE scope='fresh:fxembed'",
            "UPDATE source_progress SET observed_from=NULL WHERE scope='head:fxembed'",
            "UPDATE queue_job_sources SET limited=1 WHERE last_ok AND source='official'",
            "UPDATE queue_job_sources SET last_ok=false WHERE source='official'",
            """UPDATE targets SET capture_policy='{"scheduled":false}'""",
            """UPDATE targets SET capture_policy='{"reply":true}'""",
        ):
            with self.subTest(change=change), self.db.transaction(force_rollback=True):
                self.db.execute(change)
                jobs.recover_scheduled_jobs(self.db)
                current = self.db.execute("SELECT state FROM jobs WHERE dedupe_key='head'").fetchone()
                self.assertEqual(current["state"], "leased" if "state='leased'" in change else "ready")
        for _ in range(2):
            jobs.recover_scheduled_jobs(self.db)
        row = self.db.execute("""SELECT j.state,j.attempts,j.payload->'checkpointExhausted' AS spent,
            p.cursor,p.pages,t.next_sync=now()+interval '20 minutes' AS stable FROM jobs j
            JOIN source_progress p ON p.scope=j.dedupe_key||':fxembed' CROSS JOIN targets t
            WHERE j.dedupe_key='head'""").fetchone()
        self.assertEqual(row, {"state": "paused", "attempts": 7, "spent": True, "cursor": "same-cursor",
                              "pages": 25, "stable": True})

    def test_spent_increment_only_parks_after_newer_scans_verify_the_same_range(self):
        self.spent_increment()
        for change in (
            "UPDATE source_progress SET state='in_progress' WHERE scope='head:fxembed'",
            "UPDATE source_progress SET state='posts_only' WHERE scope='fresh:fxembed'",
            "UPDATE source_progress SET observed_from=now() WHERE scope='fresh:fxembed'",
            "UPDATE source_progress SET updated_at=now() WHERE scope='head:fxembed'",
            "UPDATE jobs SET attempts=5 WHERE dedupe_key='head'",
            "UPDATE jobs SET state='ready' WHERE dedupe_key='fresh'",
            "UPDATE jobs SET created_at=now()-interval '3 hours' WHERE dedupe_key='fresh'",
            """UPDATE jobs SET payload=payload||'{"anchorUserId":"8"}' WHERE dedupe_key='fresh'""",
            """UPDATE jobs SET payload=payload||'{"headRoute":"replies"}' WHERE dedupe_key='fresh'""",
            """UPDATE jobs SET payload=payload||'{"coverageFollowup":true}' WHERE dedupe_key='head'""",
            """UPDATE jobs SET payload=payload||'{"recent":false}' WHERE dedupe_key='head'""",
            """UPDATE jobs SET payload=payload||'{"listingHeads":{"statuses":["91","91"]}}'
                WHERE dedupe_key='head'""",
            """UPDATE jobs SET payload=payload||'{"forceNext":"single"}' WHERE dedupe_key='head'""",
            """UPDATE targets SET capture_policy='{"scheduled":false}'""",
            "UPDATE targets SET state='syncing'",
            "UPDATE queue_job_sources SET limited=1 WHERE source='official'",
            "UPDATE queue_job_sources SET limited=1 WHERE source='pool'",
            "UPDATE queue_job_sources SET failed=1 WHERE source='pool'",
            "UPDATE queue_job_sources SET added=2 WHERE source='pool'",
        ):
            with self.subTest(change=change), self.db.transaction(force_rollback=True):
                self.db.execute(change)
                jobs.recover_scheduled_jobs(self.db)
                self.assertEqual(self.db.execute(
                    "SELECT state FROM jobs WHERE dedupe_key='head'").fetchone()["state"], "ready")
        for _ in range(2):
            jobs.recover_scheduled_jobs(self.db)
        row = self.db.execute("""SELECT j.state,j.attempts,j.payload->'checkpointExhausted' AS spent,
            p.cursor,p.pages,t.next_sync=now()+interval '20 minutes' AS stable FROM jobs j
            JOIN source_progress p ON p.scope=j.dedupe_key||':fxembed' CROSS JOIN targets t
            WHERE j.dedupe_key='head'""").fetchone()
        self.assertEqual(row, {"state": "paused", "attempts": 7, "spent": True, "cursor": "same-cursor",
                              "pages": 25, "stable": True})

    def test_replayed_history_must_use_the_same_issuer_for_hold_and_diagnostics(self):
        from test_source_manager import replica

        from worker import source_registry

        catalogue = source_registry.validate({"version": 1, "sources": [replica("north")]})
        self.enterContext(patch.dict("os.environ", FXEMBED_MIRROR_ENABLED="1"))
        self.enterContext(patch.object(source_registry, "installed", return_value=catalogue))
        peer = catalogue["north"]
        self.repeated_history()
        self.db.execute("UPDATE jobs SET payload=payload||jsonb_build_object('readerIssuer',%s::text)", (peer.issuer,))
        jobs.recover_scheduled_jobs(self.db)
        self.assertEqual(self.db.execute("SELECT state FROM jobs").fetchone()["state"], "ready")
        self.db.execute("""UPDATE jobs SET payload=jsonb_set(payload,'{publicHandoff,failed}',to_jsonb(%s::text))""",
                        (peer.provider,))
        jobs.recover_scheduled_jobs(self.db)
        self.assertEqual(self.db.execute("SELECT state FROM jobs").fetchone()["state"], "ready")
        self.db.execute("UPDATE queue_job_sources SET source=%s WHERE source='official'", (peer.series,))
        jobs.recover_scheduled_jobs(self.db)
        self.assertEqual(self.db.execute("SELECT state FROM jobs").fetchone()["state"], "paused")

    def test_five_issuer_failures_and_a_long_replayed_peer_do_not_buy_seven_more_retries(self):
        self.repeated_history()
        self.db.execute("""UPDATE jobs SET state='paused', attempts=5,
                   payload=payload||'{"sweepsQueued":true,"pool":{"uid":"9","route":"statuses",
                        "paged":true,"listing":true,"outcome":"replayed","pages":97,"added":1119}}'""")
        self.db.execute("""UPDATE queue_job_sources SET requests=98,failed=1,saved_pages=97,measured_pages=97,
                            added=1119,duplicate_posts=784,empty_pages=2,last_at=now()-interval '7 minutes'
                            WHERE source='pool'""")
        self.db.execute("UPDATE source_progress SET pages=56,state='partial_scan',updated_at=now()")
        for change in (
            "UPDATE jobs SET lease_token=lease_token+1",
            "UPDATE jobs SET payload=payload||'{\"privateUid\":\"9\"}'",
            "UPDATE jobs SET payload=payload||'{\"forceNext\":\"single\"}'",
            "UPDATE jobs SET payload=jsonb_set(payload,'{pool,next}','\"issuer\"')",
            "UPDATE jobs SET payload=jsonb_set(payload,'{pool,outcome}','\"end\"')",
            "UPDATE source_progress SET pages=99",
            "UPDATE queue_job_sources SET last_status=429",
            "UPDATE queue_job_sources SET duplicate_posts=0",
            "UPDATE queue_job_sources SET added=1118 WHERE source='pool'",
            "UPDATE queue_job_sources SET saved_pages=96",
        ):
            with self.subTest(change=change), self.db.transaction(force_rollback=True):
                self.db.execute(change)
                jobs.recover_scheduled_jobs(self.db)
                self.assertIsNone(self.db.execute("SELECT payload->>'checkpointExhausted' v FROM jobs").fetchone()["v"])
        for _ in range(2):
            jobs.recover_scheduled_jobs(self.db)
        result = self.db.execute("""SELECT j.state,j.attempts,j.max_attempts,j.payload->>'checkpointExhausted' closed,
                  j.payload->'pool'->>'added' total,p.cursor,p.pages,t.next_sync=now()+interval '20 minutes' stable
                  FROM jobs j CROSS JOIN source_progress p CROSS JOIN targets t""").fetchone()
        self.assertEqual(result, {"state": "paused", "attempts": 5, "max_attempts": 5, "closed": "true",
                                  "total": "1119", "cursor": "same-cursor", "pages": 56, "stable": True})

    def test_failed_checkpoint_and_exhausted_peer_stop_without_rearming_or_losing_progress(self):
        self.repeated_history()
        jobs.recover_scheduled_jobs(self.db)
        outcome = self.db.execute("""SELECT j.state,j.attempts,j.last_error_code,p.pages,p.cursor,
                   j.payload->'checkpointExhausted' closed,t.next_sync=now()+interval '20 minutes' untouched
                   FROM jobs j CROSS JOIN targets t CROSS JOIN source_progress p WHERE j.dedupe_key='head'""").fetchone()
        self.assertEqual(outcome, {"state": "paused", "attempts": 4, "last_error_code": "http_500",
                                   "closed": True, "pages": 25, "cursor": "same-cursor", "untouched": True})
        self.db.execute("UPDATE jobs SET attempts=5")
        jobs.recover_scheduled_jobs(self.db)
        manual = self.db.execute(sql.SQL("SELECT state,{} AS revised FROM jobs j WHERE dedupe_key='head'").format(
            retry_payload(sql.SQL("j.payload")))).fetchone()
        self.assertEqual(manual["state"], "paused")
        self.assertNotIn("checkpointExhausted", manual["revised"])
        self.assertEqual(manual["revised"]["pageHistory"], ["archived"])

    def test_interrupted_review_of_duplicate_head_preserves_timer_and_does_not_extend_retries(self):
        self.repeated_history()
        self.db.execute("""UPDATE targets SET head_ids=ARRAY['81']""")
        self.db.execute("""UPDATE jobs SET attempts=5,max_attempts=12,payload=payload||'{
                         "recent":true,"matchedAnchors":true,"anchors":[],"listingHeads":{"statuses":["81"]},
                         "recheckedPool":true,"pool":{"uid":"9","route":"statuses","priorPages":2,
                         "paged":true,"listing":true,"outcome":"interrupted","added":0}}'::jsonb""")
        self.db.execute("UPDATE source_progress SET state='partial_scan',pages=1")
        self.db.execute("""UPDATE queue_job_sources SET requests=3,failed=1,saved_pages=2,measured_pages=2,
                        empty_pages=0,last_ok=false,last_status=NULL,last_at=now()-interval '1 minute'
                        WHERE source='pool'""")
        for edit in (
            "UPDATE jobs SET attempts=4",
            "UPDATE jobs SET lease_token=lease_token+1",
            "UPDATE jobs SET payload=payload||'{\"privateUid\":\"9\"}'",
            "UPDATE jobs SET payload=payload-'recheckedPool'",
            "UPDATE jobs SET payload=payload-'matchedAnchors'",
            "UPDATE jobs SET payload=jsonb_set(payload,'{pool,next}','\"still-live\"')",
            "UPDATE jobs SET payload=jsonb_set(payload,'{pool,priorPages}','3')",
            "UPDATE source_progress SET pages=2",
            "UPDATE queue_job_sources SET added=1 WHERE source='pool'",
            "UPDATE queue_job_sources SET last_status=429 WHERE source='pool'",
            "UPDATE queue_job_sources SET last_status=403 WHERE source='pool'",
            "UPDATE queue_job_sources SET last_status=503 WHERE source='official'",
            "UPDATE queue_job_sources SET saved_pages=1 WHERE source='pool'",
            "UPDATE queue_job_sources SET failed=4 WHERE source='official'",
            "UPDATE targets SET capture_policy=capture_policy||'{\"scheduled\":false}'",
            "UPDATE targets SET head_ids=ARRAY['82']",
            "UPDATE targets SET state='disabled'",
        ):
            with self.subTest(edit=edit), self.db.transaction(force_rollback=True):
                self.db.execute(edit)
                jobs.recover_scheduled_jobs(self.db)
                self.assertEqual(self.db.execute("SELECT state FROM jobs WHERE dedupe_key='head'").fetchone()["state"], "ready")
        for status in (None, 500):
            with self.subTest(status=status), self.db.transaction(force_rollback=True):
                self.db.execute("UPDATE queue_job_sources SET last_status=%s WHERE source='pool'", (status,))
                jobs.recover_scheduled_jobs(self.db)
                jobs.recover_scheduled_jobs(self.db)
                outcome = self.db.execute("""SELECT j.state,j.attempts,j.last_error_code,p.pages,p.cursor,
                         j.payload->'checkpointExhausted' closed,t.next_sync=now()+interval '20 minutes' untouched
                         FROM jobs j CROSS JOIN targets t CROSS JOIN source_progress p WHERE j.dedupe_key='head'""").fetchone()
                self.assertEqual(outcome, {"state": "paused", "attempts": 5, "last_error_code": "http_500",
                                           "closed": True, "pages": 1, "cursor": "same-cursor", "untouched": True})
                self.assertIsNone(jobs.claim(self.db, lane="pool"))
                self.assertIsNone(jobs.claim(self.db, lane="source"))
                manual = sql.SQL("SELECT {} AS revised FROM jobs j WHERE dedupe_key='head'").format(
                    retry_payload(sql.SQL("j.payload")))
                resumed = self.db.execute(manual).fetchone()["revised"]
                self.assertNotIn("checkpointExhausted", resumed)
                self.assertTrue(resumed["recheckedPool"])
                self.assertEqual(resumed["pool"], {"uid": "9", "route": "statuses", "priorPages": 2, "added": 0})
                self.db.execute("""UPDATE jobs SET payload=jsonb_set(payload,'{pool,next}','"live"')""")
                held = self.db.execute(manual).fetchone()["revised"]["pool"]
                self.assertTrue(held["listing"])
                self.assertEqual(held["next"], "live")

    def test_never_close_a_healthy_partial_changed_or_inflight_peer(self):
        self.repeated_history()
        for edit in (
            "UPDATE jobs SET attempts=3",
            "UPDATE jobs SET lease_token=lease_token+1",
            "UPDATE jobs SET payload=payload||'{\"privateUid\":\"9\"}'",
            "UPDATE jobs SET payload=jsonb_set(payload,'{pool,next}','\"issuer\"')",
            "UPDATE source_progress SET updated_at=now()",
            "UPDATE source_progress SET state='in_progress'",
            "UPDATE queue_job_sources SET added=1 WHERE source='pool'",
            "UPDATE queue_job_sources SET last_status=429 WHERE source='official'",
            "UPDATE queue_job_sources SET empty_pages=0 WHERE source='pool'",
            "UPDATE queue_job_sources SET last_route='replies' WHERE source='pool'",
            "UPDATE queue_job_sources SET saved_pages=0 WHERE source='pool'",
            "UPDATE queue_job_sources SET limited=1 WHERE source='pool'",
            "UPDATE queue_job_sources SET duplicate_posts=0 WHERE source='pool'",
        ):
            with self.subTest(edit=edit), self.db.transaction(force_rollback=True):
                self.db.execute(edit)
                jobs.recover_scheduled_jobs(self.db)
                row = self.db.execute("SELECT state,payload FROM jobs WHERE dedupe_key='head'").fetchone()
                self.assertEqual(row["state"], "ready")
                self.assertNotIn("checkpointExhausted", row["payload"])

    def test_do_not_touch_private_refused_recent_changed_or_saved_probes(self):
        for edit in (
            "INSERT INTO protected_authors(user_id,handle) VALUES ('9','folio')",
            "UPDATE jobs SET payload=payload||'{\"sourceRefused\":true}'",
            "UPDATE jobs SET payload=payload||'{\"privateUid\":\"9\"}'",
            "UPDATE jobs SET lease_token=lease_token+1",
            "UPDATE jobs SET payload=jsonb_set(payload,'{pool,next}','\"issuer\"')",
            "UPDATE jobs SET attempts=1",
            "UPDATE queue_job_sources SET last_at=now()",
            "UPDATE queue_job_sources SET saved_pages=1",
            "UPDATE queue_job_sources SET last_status=403",
            "UPDATE targets SET state='disabled'",
            "UPDATE targets SET capture_policy='{}'",
            "INSERT INTO source_progress(scope,cursor,state) VALUES ('head:fxembed','secret','in_progress')",
        ):
            with self.subTest(edit=edit), self.db.transaction(force_rollback=True):
                self.blocked()
                self.db.execute(edit)
                old = self.db.execute("SELECT * FROM jobs WHERE dedupe_key='head'").fetchone()
                jobs.recover_scheduled_jobs(self.db)
                self.assertEqual(self.db.execute("SELECT * FROM jobs WHERE dedupe_key='head'").fetchone(), old)
