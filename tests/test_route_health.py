from contextlib import nullcontext
from unittest import TestCase
from unittest.mock import patch

from worker import jobs, route_health, sources
from worker.crawl import dashboard
from worker.database import connect
from worker.ingest import queue
from worker.media import UpstreamError


class RouteHealthTests(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.transport = self.enterContext(patch("worker.sources.request_json"))
        self.enterContext(patch("worker.route_health.connect", return_value=nullcontext(self.db)))
        self.enterContext(route_health.monitor())

    def read(self, owner, cursor="opaque", route="statuses", secondary=False):
        return sources.fetch_page(
            "fxembed", "timeline", "id:" + owner, cursor, profile=route, secondary=secondary
        )

    def outage(self, route="statuses", cursor="opaque"):
        self.transport.side_effect = UpstreamError(500)
        for uid in ("11", "12", "13"):
            with self.assertRaises(UpstreamError):
                self.read(uid, cursor, route)
        self.transport.side_effect = None
        self.transport.return_value = {"results": []}

    def test_ongoing_failure_suppresses_only_its_route_and_page_class(self):
        self.outage()
        with self.assertRaises(route_health.Cooling):
            self.read("14")
        self.assertEqual(self.transport.call_count, 3)
        self.read("15", None)
        self.read("16", route="media")
        with patch.dict("os.environ", {"FXEMBED_SECONDARY_ORIGIN": "https://mirror.example.com"}):
            self.read("17", None, secondary=True)
        self.assertEqual(self.transport.call_count, 6)
        self.db.execute("update timeline_health set retry_at=now()-interval '1 second'")
        self.read("18")
        self.assertFalse(dashboard(self.db, {})["routeCooldowns"])

    def test_cooling_does_not_claim_or_consume_retry_budget(self):
        self.outage()
        queue(
            self.db,
            "timeline",
            "folio",
            {
                "handle": "folio",
                "scope": "folio",
                "source": "fxembed",
                "profileRoute": "statuses",
                "anchorUserId": "19",
            },
        )
        self.db.execute(
            "insert into source_progress(scope,state,cursor,pages) values('folio:fxembed','in_progress','opaque',3)"
        )
        self.db.execute("update jobs set last_error_code='http_500',attempts=3")
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        data = dashboard(self.db, {"filter": "retry"})
        self.assertEqual(len(data["routeCooldowns"]), 1)
        r = data["jobs"][0]
        self.assertEqual(r["attempts"], 3)
        self.assertEqual(r["runAfter"], r["routeCoolingUntil"])
        self.assertEqual(r["pages"], 3)
        self.assertNotIn("opaque", str(data))
        self.db.execute("update timeline_health set retry_at=now()-interval '1 second'")
        self.assertIsNotNone(jobs.claim(self.db, lane="source"))

    def test_healthy_alternative_replaces_only_first_page(self):
        self.outage("replies", None)
        self.assertEqual(sources.anchored_page("18", None, None)[2], "statuses")
        self.assertNotIn("with_replies", self.transport.call_args.args[1])
        self.assertEqual(self.transport.call_count, 4)

    def test_yield_one_probe_then_back_off_if_still_unhealthy(self):
        self.outage()
        self.db.execute("update timeline_health set retry_at=now()-interval '1 second'")
        self.transport.side_effect = UpstreamError(502)
        with self.assertRaises(UpstreamError):
            self.read("17")
        with self.assertRaises(route_health.Cooling):
            self.read("18")
        self.assertEqual(self.transport.call_count, 4)
        self.assertTrue(
            self.db.execute(
                "select retry_at>clock_timestamp()+interval '9 minutes' as later from timeline_health where route='statuses' and pagination"
            ).fetchone()["later"]
        )

    def test_one_owner_and_auth_or_rate_errors_do_not_trip_shared_breaker(self):
        for code in (500, 500, 500, 500, 404, 401, 403, 429, 410):
            self.transport.side_effect = UpstreamError(code)
            with self.assertRaises(UpstreamError):
                self.read("14")
        self.assertFalse(dashboard(self.db, {})["routeCooldowns"])
