"""Only explicit public retries can release unsuccessful pool probes."""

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
