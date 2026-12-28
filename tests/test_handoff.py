"""Exercise the early-claim predicate in the same temporary PostgreSQL schema as jobs."""

from datetime import UTC, datetime, timedelta
from unittest import TestCase
from unittest.mock import patch

from psycopg import sql

from worker import handoff, jobs, mirror_progress, provider_limit, route_health
from worker.database import connect
from worker.ingest import queue
from worker.media import UpstreamError
from worker.sources import SourceError


class PublicHandoff(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)

    def start(self, kind="status", **fields):
        payload = {"source": "fxembed", "scope": "test", **fields}
        if kind == "status":
            payload["id"] = "21"
        else:
            payload["handle"] = "folio"
            self.db.execute(
                "INSERT INTO targets(handle,user_id,source,state) VALUES ('folio','9','fxembed','syncing')"
            )
        queue(self.db, kind, "one", payload)
        return jobs.claim(self.db, lane="source")

    def fail(self, job, error, code):
        jobs.fence(self.db, job)
        handoff.record(self.db, job, error)
        jobs.release(self.db, job, "ready", 900, code)

    def due(self, lane):
        joins = sql.SQL("")
        due = sql.SQL("jobs.state='ready' AND jobs.run_after<=now()")
        if lane == "mirror":
            joins = mirror_progress.JOINS
            due = sql.SQL("TRUE") + mirror_progress.ELIGIBLE
        query = sql.SQL("SELECT jobs.job_id FROM jobs {} WHERE {}").format(
            joins, handoff.eligible(lane, due)
        )
        return self.db.execute(query).fetchone() is not None

    def test_official_error_releases_one_early_turn_without_ping_pong(self):
        job = self.start()
        self.fail(job, UpstreamError(500), "http_500")
        self.assertTrue(self.due("mirror"))
        self.assertFalse(self.due("source"))
        self.assertFalse(self.due("pool"))
        borrowed = self.db.execute(
            """UPDATE jobs SET state='leased',lease_owner='mirror-test',lease_token=lease_token+1,
               lease_until=now()+interval '1 minute',attempts=attempts+1,updated_at=now()
               RETURNING *"""
        ).fetchone()
        self.fail(borrowed, TimeoutError(), "TimeoutError")
        for lane in ("source", "mirror", "archive", "all"):
            self.assertFalse(self.due(lane))
        self.db.execute("UPDATE jobs SET run_after=now()")
        self.fail(jobs.claim(self.db, lane="source"), UpstreamError(408), "http_408")
        self.assertTrue(self.due("mirror"))

    def test_error_issuer_takes_precedence_over_lease_owner(self):
        failure = ConnectionError()
        failure.provider = provider_limit.MIRROR
        self.fail(self.start(), failure, "ConnectionError")
        for lane in ("source", "all", "archive"):
            self.assertTrue(self.due(lane))
        for lane in ("mirror", "download", "pool", "export"):
            self.assertFalse(self.due(lane))

    def test_wait_access_and_provider_hints_have_no_early_claim(self):
        job = self.start()
        for error in (
            UpstreamError(503, 85),
            UpstreamError(429),
            UpstreamError(401),
            UpstreamError(403),
            SourceError("restricted", "post_restricted"),
            provider_limit.Waiting(datetime.now(UTC) + timedelta(minutes=1)),
        ):
            with self.subTest(error=type(error).__name__):
                handoff.record(self.db, job, error)
                self.assertNotIn("publicHandoff", job["payload"])
        failure = UpstreamError(500)
        failure.pool_blocked = True
        self.fail(job, failure, "http_500")
        self.assertFalse(self.due("mirror"))

    def test_holds_exclusions_and_foreign_progress_remain_authoritative(self):
        self.fail(self.start(), UpstreamError(503), "http_503")
        self.assertTrue(self.due("mirror"))
        self.db.execute(
            "INSERT INTO provider_cooldowns VALUES ('fxembed',now()+interval '1 hour')"
        )
        self.db.execute(
            "INSERT INTO public_target_holds VALUES ('fxembed','post:21',now()+interval '1 hour')"
        )
        self.assertFalse(self.due("mirror"))
        self.db.execute("DELETE FROM provider_cooldowns")
        self.db.execute(
            "INSERT INTO source_progress(scope,state,cursor) VALUES ('test:fxembed','in_progress','foreign')"
        )
        self.assertFalse(self.due("mirror"))
        self.db.execute("UPDATE source_progress SET cursor=NULL,pages=1")
        self.assertFalse(self.due("mirror"))
        self.db.execute("DELETE FROM source_progress")
        self.assertTrue(self.due("mirror"))
        self.db.execute("INSERT INTO exclusions(post_id) VALUES ('21')")
        self.assertFalse(self.due("mirror"))

    def test_a_changed_lease_or_new_error_cannot_reuse_the_permit(self):
        self.fail(self.start(), UpstreamError(500), "http_500")
        self.db.execute("UPDATE jobs SET last_error_code='http_429'")
        self.assertFalse(self.due("mirror"))
        self.db.execute(
            "UPDATE jobs SET last_error_code='http_500',lease_token=lease_token+1"
        )
        self.assertFalse(self.due("mirror"))

    def test_timeline_requires_the_same_public_owner_and_a_usable_route(self):
        error = route_health.Cooling(datetime.now(UTC) + timedelta(minutes=2))
        self.fail(
            self.start("timeline", userId="9", profileRoute="statuses"),
            error,
            "route_cooling",
        )
        self.assertTrue(self.due("mirror"))
        self.db.execute(
            """INSERT INTO timeline_health(source,route,pagination,level,retry_at)
               VALUES ('mirror','statuses',false,1,now()+interval '1 minute')"""
        )
        self.assertFalse(self.due("mirror"))
        self.db.execute("DELETE FROM timeline_health")
        self.db.execute(
            "INSERT INTO protected_authors(user_id,handle) VALUES ('9','folio')"
        )
        self.assertFalse(self.due("mirror"))
        self.db.execute("DELETE FROM protected_authors")
        self.db.execute("UPDATE targets SET user_id='10'")
        self.assertFalse(self.due("mirror"))

    def test_mirror_timeline_failure_keeps_explicit_delays_and_private_scopes(self):
        error = UpstreamError(502)
        error.provider = provider_limit.MIRROR
        self.fail(self.start("timeline", userId="9"), error, "http_502")
        self.assertTrue(self.due("source"))
        self.assertFalse(self.due("mirror"))
        self.db.execute("UPDATE targets SET state='disabled'")
        self.assertFalse(self.due("source"))
        self.db.execute("UPDATE targets SET state='syncing'")
        self.db.execute('UPDATE jobs SET payload=payload||\'{"privateUid":"9"}\'')
        self.assertFalse(self.due("source"))

    def test_official_continuation_preserves_independent_mirror_head(self):
        self.enterContext(
            patch.dict(
                "os.environ", {"FXEMBED_SECONDARY_ORIGIN": "https://mirror.example.org"}
            )
        )
        job = self.start("timeline", userId="9", profileRoute="statuses")
        self.db.execute(
            """INSERT INTO source_progress(scope,state,pages,cursor)
               VALUES ('test:fxembed','in_progress',7,'official-only')"""
        )
        self.fail(job, UpstreamError(500), "http_500")
        self.assertTrue(self.due("mirror"))
        self.assertFalse(self.due("source"))
        with patch("worker.jobs.fetch_page", return_value=([], None)) as read:
            jobs.process_mirror(self.db, jobs.claim(self.db, lane="mirror"))
        read.assert_called_once_with(
            "fxembed", "timeline", "id:9", None, profile="statuses", secondary=True
        )
        saved = self.db.execute(
            "SELECT cursor,pages FROM source_progress WHERE scope='test:fxembed'"
        ).fetchone()
        self.assertEqual(saved, {"cursor": "official-only", "pages": 7})
