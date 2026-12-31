"""Read budget and page consistency under a changing collection queue."""

from unittest import TestCase
from unittest.mock import Mock, patch

from worker import crawl
from worker.database import connect
from worker.ingest import guard, queue


class DashboardReadTests(TestCase):
    def test_one_classification_for_counts_clamped_page_and_watched_work(self):
        db = connect()
        self.addCleanup(db.close)
        self.addCleanup(db.rollback)
        for key in range(1, crawl.PAGE_SIZE + 3):
            queue(db, "status", str(key), {"source": "fxembed", "id": str(key)})
        db.execute("UPDATE jobs SET state='succeeded' WHERE dedupe_key='1'")
        watch = db.execute("SELECT job_id::text id FROM jobs WHERE dedupe_key='1'").fetchone()["id"]
        observed = Mock(wraps=db)
        result = crawl.dashboard(observed, {"filter": "queued", "page": "900", "watch": watch}, private=[])
        self.assertEqual(result["counts"]["active"], crawl.PAGE_SIZE + 1)
        self.assertEqual((result["pages"], result["page"]), (2, 2))
        self.assertEqual([j["target"] for j in result["jobs"]], ["2"])
        self.assertEqual([j["id"] for j in result["watched"]], [watch])
        queries = [str(call.args[0]) for call in observed.execute.call_args_list]
        # Every classification evaluates the shared visibility predicate.
        self.assertEqual(sum("merged_sweep" in q and "h.followup" in q for q in queries), 1)
        for query in queries:
            self.assertNotRegex(query.upper(), r"FOR (?:NO KEY )?UPDATE|PG_ADVISORY")
            # A per-job lookup in the full progress table used to run even
            # for every completed conversation not shown on the current page.
            self.assertNotIn("LEFT JOIN source_progress sp ON sp.scope=t.scope", query)

    def test_cooling_sources_and_routes_share_one_read_with_long_walks(self):
        from psycopg.types.json import Jsonb

        db = connect()
        self.addCleanup(db.close)
        self.addCleanup(db.rollback)
        db.execute("""INSERT INTO provider_cooldowns VALUES ('fxembed_pool',now()+interval '15 minutes'),
                       ('fxembed_mirror',now()-interval '1 hour')""")
        db.execute("""INSERT INTO timeline_health(source,route,pagination,level,retry_at,last_error_code)
                      VALUES ('official','replies',true,2,now()+interval '1 minute','http_500')""")
        queue(db, "timeline", "walk", {"source": "fxembed", "handle": "folio", "scope": "walk"})
        db.execute("""UPDATE jobs SET payload=payload||%s,state='succeeded' WHERE dedupe_key='walk'""",
                   (Jsonb({"anchorUserId": "42", "headRoute": "replies",
                           "pageHistory": [str(i) * 64 for i in range(1200)]}),))
        observed = Mock(wraps=db)
        data = crawl.dashboard(observed, {}, private=[])
        self.assertIsNotNone(data["poolCoolingUntil"])
        self.assertIsNone(data["mirrorCoolingUntil"])
        self.assertIsNone(data["providerCoolingUntil"])
        self.assertEqual([r["route"] for r in data["routeCooldowns"]], ["replies"])
        self.assertNotIn("provider", data["routeCooldowns"][0])
        self.assertEqual([(j["target"], j["state"]) for j in data["jobs"]], [("folio", "succeeded")])
        self.assertLessEqual(observed.execute.call_count, 4)

    def test_alternate_sources_share_one_read_without_double_counting(self):
        db = connect()
        self.addCleanup(db.close)
        self.addCleanup(db.rollback)
        self.enterContext(patch("worker.pool_client.enabled", return_value=True))
        self.enterContext(patch("worker.sources.secondary_origin", return_value="https://example.invalid"))
        for key in range(1, crawl.PAGE_SIZE + 3):
            queue(db, "status", str(key), {"source": "fxembed", "id": str(key)})
        observed = Mock(wraps=db)
        with patch("worker.public_sources.ready_alternatives") as eligibility:
            crawl.dashboard(observed, {}, private=[])
            eligibility.assert_not_called()
        reads = observed.execute.call_count
        observed.reset_mock()
        db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed',now()+interval '10 minutes')")
        result = crawl.dashboard(observed, {}, private=[])
        self.assertEqual(observed.execute.call_count, reads)
        self.assertEqual(result["breakdown"]["queuedDue"], crawl.PAGE_SIZE + 2)
        self.assertEqual(result["breakdown"]["queuedCooling"], 0)
        self.assertEqual(len(result["jobs"]), crawl.PAGE_SIZE)
        for row in result["jobs"]:
            self.assertEqual(row["readySources"], ["mirror", "pool"])
            self.assertIsNone(row["requestSource"])
        for call in observed.execute.call_args_list:
            self.assertNotRegex(str(call.args[0]).upper(), r"FOR (?:NO KEY )?UPDATE|PG_ADVISORY")

    def test_partial_lookup_agrees_with_per_job_policy(self):
        from worker import pending

        db = connect()
        self.addCleanup(db.close)
        self.addCleanup(db.rollback)
        for i, (state, replies, count) in enumerate((
            ("partial_scan", None, None), ("media_only", None, None),
            ("posts_only", None, None), ("endpoint_exhausted", "status_only", 0),
            ("endpoint_exhausted", "status_only", None), ("endpoint_exhausted", "partial", 2),
            ("endpoint_exhausted", "visible_only", 5), ("endpoint_exhausted", "endpoint_exhausted", 3),
        )):
            scope = str(i + 1)
            queue(db, "status", scope, {"id": scope, "scope": scope, "source": "fxembed"})
            db.execute("""INSERT INTO source_progress(scope,state,reply_state,reported_replies)
                          VALUES (%s,%s,%s,%s)""", (scope + ":fxembed", state, replies, count))
        db.execute("UPDATE jobs SET state='succeeded' WHERE job_type='status'")
        expected = db.execute(
            """SELECT j.job_id::text AS id FROM jobs j JOIN collection_tasks t USING(job_id)
               LEFT JOIN source_progress p ON p.scope=t.scope """ + pending.COVERAGE_HISTORY +
            " WHERE " + pending.needs_coverage("p")
        ).fetchall()
        self.assertEqual(len(expected), 5)
        actual = crawl.dashboard(db, {"filter": "partial"}, private=[])
        self.assertEqual({j["id"] for j in actual["jobs"]}, {j["id"] for j in expected})

    def test_read_only_dashboard_stays_available_during_a_queue_write(self):
        writer = connect()
        self.addCleanup(writer.close)
        self.addCleanup(writer.rollback)
        guard(writer)
        queue(writer, "status", "401", {"source": "fxembed", "id": "401"})

        with connect() as reader:
            reader.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            reader.execute("SET LOCAL lock_timeout='200ms'")
            result = crawl.dashboard(reader, {"filter": "queued"}, private=[])
            self.assertEqual(result["jobs"], [])
            self.assertEqual(result["counts"]["all"], 0)
            locks = reader.execute(
                """SELECT mode FROM pg_locks
                   WHERE pid=pg_backend_pid() AND relation='jobs'::regclass"""
            ).fetchall()
            self.assertEqual({row["mode"] for row in locks}, {"AccessShareLock"})


    def test_compact_receipts_follow_reopen_retirement_and_private_visibility(self):
        db = connect()
        self.addCleanup(db.close)
        self.addCleanup(db.rollback)
        for key in range(1, 76):
            queue(db, "status", str(key), {"source": "fxembed", "id": str(key)})
        queue(db, "timeline", "hidden", {"source": "fxembed", "handle": "hidden"})
        queue(db, "download", "outside", {"variant": 1})
        db.execute("""UPDATE jobs SET state='succeeded',updated_at=now()-interval '180 days'""")
        oldest = db.execute("SELECT job_id FROM jobs WHERE dedupe_key='1'").fetchone()["job_id"]
        db.execute("UPDATE jobs SET state='ready' WHERE dedupe_key='3'")
        db.execute("""UPDATE jobs SET payload=payload||'{"retiredReason":"remote_post"}'
                      WHERE dedupe_key='4'""")
        db.execute("UPDATE jobs SET last_error_code='merged_sweep' WHERE dedupe_key='5'")
        db.execute("DELETE FROM jobs WHERE dedupe_key='6'")
        db.execute("""UPDATE jobs SET payload=jsonb_set(payload,'{id}','"112"') WHERE dedupe_key='75'""")
        rows = db.execute("SELECT job_id,target FROM collection_history WHERE listed").fetchall()
        self.assertEqual(len(rows), 72)
        self.assertIn("112", {r["target"] for r in rows})
        private = [{"kind": "timeline", "target": "Hidden", "id": "9999999"}]
        result = crawl.dashboard(db, {"filter": "done", "page": "99", "watch": str(oldest)}, private=private)
        self.assertEqual((result["page"], result["pages"], result["counts"]["done"]), (3, 3, 71))
        self.assertEqual([r["target"] for r in result["jobs"]], [*map(str, range(15, 6, -1)), "2", "1"])
        self.assertEqual(result["watched"], [])  # Already on this page.
        db.execute("UPDATE jobs SET state='succeeded',updated_at=now() WHERE dedupe_key='3'")
        result = crawl.dashboard(db, {"watch": str(oldest)}, private=private)
        self.assertEqual(result["jobs"][0]["target"], "3")
        self.assertEqual(result["counts"]["all"], 72)
        self.assertEqual([r["target"] for r in result["watched"]], ["1"])

    def test_older_gaps_stay_actionable_only_for_independent_walks(self):
        db = connect()
        self.addCleanup(db.close)
        self.addCleanup(db.rollback)
        for i in range(4):
            queue(db, "timeline", "walk-" + str(i), {
                "handle": "folio", "source": "fxembed", "scope": str(i),
                "backlog": i == 1, "anchorUserId": "42",
            })
            if i < 3:
                db.execute("""INSERT INTO source_progress(scope,state) VALUES (%s,'partial_scan')""",
                           (str(i) + ":fxembed",))
        db.execute("""UPDATE jobs SET state='succeeded' WHERE job_type='timeline'""")
        result = crawl.dashboard(db, {}, private=[])
        self.assertEqual(result["counts"], {"active": 0, "done": 1, "partial": 1, "paused": 0, "all": 2})
        db.execute("UPDATE jobs SET state='ready' WHERE dedupe_key='walk-3'")
        result = crawl.dashboard(db, {}, private=[])
        self.assertEqual(result["counts"], {"active": 1, "done": 0, "partial": 1, "paused": 0, "all": 2})
        db.execute("DELETE FROM jobs WHERE dedupe_key='walk-3'")
        result = crawl.dashboard(db, {"filter": "partial"}, private=[])
        self.assertEqual(result["counts"]["partial"], 2)
        self.assertTrue(all(row["needsCoverage"] for row in result["jobs"]))
