"""Read budget and page consistency under a changing collection queue."""

from unittest import TestCase
from unittest.mock import Mock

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
        self.assertEqual(sum("merged_sweep" in q and "coverageFollowup" in q for q in queries), 1)
        for query in queries:
            self.assertNotRegex(query.upper(), r"FOR (?:NO KEY )?UPDATE|PG_ADVISORY")
            # A per-job lookup in the full progress table used to run even
            # for every completed conversation not shown on the current page.
            self.assertNotIn("LEFT JOIN source_progress sp ON sp.scope=t.scope", query)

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
