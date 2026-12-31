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
