"""Explicit updates and first-time archive requests are separate operations."""

import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from worker import crawl, jobs
from worker.api import app
from worker.database import connect
from worker.ingest import exclude, ingest_page, queue


def row(pid="901", uid="7", name="reader", **extra):
    return {
        "id": pid,
        "text": "archive",
        "author": {"id": uid, "screen_name": name, "handle": name, "protected": False},
        **extra,
    }


class DedupTest(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.enterContext(patch("worker.api.connect", return_value=nullcontext(self.db)))
        self.client = app.test_client()
        self.http = self.enterContext(patch("worker.sources.request_json"))

    def submit(self, text, **extra):
        return self.client.post("/api/crawl", json={"text": text, **extra})

    def finish(self, *responses):
        self.http.side_effect = list(responses)
        task = jobs.claim(self.db, lane="source")
        self.assertIsNotNone(task)
        jobs.process(self.db, task)
        self.db.execute(
            "UPDATE jobs SET updated_at=now()-interval '10 minutes' WHERE job_id=%s",
            (task["job_id"],),
        )
        return task

    def test_old_empty_sweeps_coalesce_without_losing_checkpoints_or_renewing_attempts(self):
        for key in ("older", "newer", "started", "byname", "held"):
            queue(self.db, "timeline", key, {
                "source": "fxembed", "handle": "reader", "anchorUserId": "7",
                "scope": key, "profileRoute": "statuses", "recoveryRoute": "statuses",
                "backlog": True, "byHandle": key == "byname",
            })
        self.db.execute("""INSERT INTO source_progress(scope,state,pages,cursor)
                          VALUES ('started:fxembed','in_progress',4,'next-page')""")
        self.db.execute("UPDATE jobs SET attempts=4 WHERE dedupe_key='older'")
        self.db.execute("UPDATE jobs SET state='paused',last_error_code='manual_pause' WHERE dedupe_key='held'")
        sql = (Path(__file__).resolve().parents[1] / "db/053_merge_empty_sweeps.sql").read_text()
        self.db.execute(sql)
        self.db.execute(sql)
        rows = {r["dedupe_key"]: r for r in self.db.execute("SELECT * FROM jobs")}
        self.assertEqual(len(rows), 5)
        self.assertEqual({k for k, v in rows.items() if v["state"] == "ready"}, {"older","started","byname"})
        self.assertEqual(rows["older"]["attempts"], 4)
        self.assertEqual(rows["held"]["last_error_code"], "manual_pause")
        self.assertEqual(rows["newer"]["payload"]["mergedInto"], rows["older"]["job_id"])
        self.assertFalse(crawl.retry_job(self.db, rows["newer"]["job_id"]))
        self.assertFalse(crawl.retry_job(self.db, rows["held"]["job_id"]))
        self.assertEqual(crawl.dashboard(self.db,{})["counts"]["all"], 4)
        self.assertEqual(self.db.execute("SELECT cursor FROM source_progress").fetchone()["cursor"],"next-page")

    def test_retry_of_old_post_cannot_duplicate_a_newer_active_task(self):
        for key in ("first", "second"):
            queue(self.db, "status", key, {"source": "fxembed", "id": "901", "scope": key})
        first = self.db.execute(
            "UPDATE jobs SET state='paused' WHERE dedupe_key='first' RETURNING job_id"
        ).fetchone()["job_id"]
        self.assertFalse(crawl.retry_job(self.db, first))

    def test_ordinary_status_inputs_share_a_finished_request_even_after_ten_minutes(self):
        url = "https://twitter.com/reader/status/901?token=discard"
        self.assertEqual(self.submit(url).json["queued"], 1)
        job = self.finish({"status": row(), "replies": []})
        duplicate = self.submit("mobile.x.com/a/statuses/901/photo/1\nx.com/i/web/status/901?abc")
        self.assertEqual(duplicate.json, {"queued": 0, "duplicates": 2, "added": 0, "excluded": 0})
        resp = self.client.post("/api/capture", json={"url": "x.com/case/status/901"})
        self.assertTrue(resp.json["duplicate"])
        self.assertEqual(
            self.db.execute("SELECT job_id FROM jobs").fetchall(), [{"job_id": job["job_id"]}]
        )
        self.assertIsNone(jobs.claim(self.db))
        self.assertEqual(self.http.call_count, 1)

    def test_explicit_snapshot_is_single_and_never_bypasses_active_pause_or_exclusion(self):
        link = "x.com/reader/status/901"
        self.submit(link)
        self.finish({"status": row(), "replies": []})
        self.assertEqual(self.submit(link).json["duplicates"], 1)
        self.assertEqual(self.submit(link, refresh=True).json["queued"], 1)
        self.assertEqual(self.submit(link, refresh=True).json["duplicates"], 1)
        task = jobs.claim(self.db)
        crawl.pause_job(self.db, task["job_id"])
        self.assertEqual(self.submit(link, refresh=True).json["duplicates"], 1)
        self.assertTrue(crawl.retry_job(self.db, task["job_id"]))
        self.finish({"status": row(text="updated"), "replies": []})
        self.assertEqual(
            self.db.execute("SELECT count(*) AS n FROM post_versions").fetchone()["n"], 2
        )
        exclude(self.db, "901")
        self.assertEqual(self.submit(link, refresh=True).json["excluded"], 1)
        self.db.execute("DELETE FROM exclusions WHERE post_id='901'")
        self.assertEqual(self.submit(link).json["queued"], 1)

    def test_refresh_intent_cannot_be_used_to_force_batch_or_account_refresh(self):
        for text, flag in [
            ("@reader", True),
            ("x.com/i/status/901\nx.com/i/status/902", True),
            ("x.com/i/status/901", "true"),
            ("x.com/i/status/901", 1),
        ]:
            with self.subTest(text=text, flag=flag):
                self.assertEqual(self.submit(text, refresh=flag).status_code, 400)
        self.assertFalse(self.db.execute("SELECT FROM jobs").fetchone())
        self.assertFalse(self.db.execute("SELECT FROM targets").fetchone())

    def test_handle_aliases_do_not_requeue_or_change_periodic_sync(self):
        self.assertEqual(self.submit("@Reader\nX.com/reader/media").json["duplicates"], 1)
        first = self.db.execute(
            "UPDATE jobs SET state='succeeded' WHERE job_type='timeline' RETURNING job_id"
        ).fetchall()
        self.assertEqual(len(first), 1)
        ingest_page(self.db, {"posts": [row()]})
        self.db.execute(
            "UPDATE targets SET user_id='7',state='waiting',next_sync=now()+interval '1 hour'"
        )
        ingest_page(self.db, {"posts": [row(pid="902", name="Renamed")]})
        before = self.db.execute("SELECT * FROM targets").fetchall()
        self.assertEqual(
            self.submit("twitter.com/READER/with_replies\n@renamed").json["duplicates"], 2
        )
        self.assertEqual(self.submit("@reader", anchorPostId="901").json["duplicates"], 1)
        self.assertEqual(self.submit("@renamed", anchorPostId="901").json["duplicates"], 1)
        duplicate = self.client.post("/api/targets", json={"handle": "@Renamed"})
        self.assertTrue(duplicate.json["duplicate"])
        self.assertEqual(self.db.execute("SELECT * FROM targets").fetchall(), before)
        self.assertEqual(self.db.execute("SELECT job_id FROM jobs").fetchall(), first)
        self.assertTrue(crawl.control_target(self.db, "reader", "sync"))
        jobs.schedule(self.db)
        self.assertEqual(jobs.claim(self.db)["job_type"], "timeline")

    def test_context_or_completed_import_does_not_replace_first_manual_capture(self):
        ingest_page(self.db, {"posts": [row(), row(pid="902")]})
        queue(self.db, "status", "enrich:902", {"id": "902", "mark": "liked", "source": "fxembed"})
        self.db.execute("UPDATE jobs SET state='succeeded'")
        self.assertEqual(self.submit("x.com/i/status/901\nx.com/i/status/902").json["queued"], 2)

    def test_finished_comment_job_satisfies_manual_add_but_not_explicit_update(self):
        self.submit("@reader")
        jobs.schedule(self.db)
        self.finish({"user": row()["author"]}, {"results": [row(replies=1)]})
        jobs.schedule(self.db)
        task = self.finish(
            {
                "status": row(replies=1),
                "replies": [row(pid="902", uid="3", name="other", replying_to={"status": "901"})],
            }
        )
        self.assertTrue(task["payload"]["replyQueue"])
        self.assertEqual(self.submit("x.com/i/status/901").json["duplicates"], 1)
        self.assertEqual(self.submit("x.com/i/status/901", refresh=True).json["queued"], 1)

    def test_manual_capture_and_pending_comment_candidate_only_request_once(self):
        self.submit("@reader")
        jobs.schedule(self.db)
        self.finish({"user": row()["author"]}, {"results": [row(replies=3)]})
        self.assertEqual(self.submit("x.com/i/status/901").json["queued"], 1)
        jobs.schedule(self.db)
        self.finish({"status": row(replies=3), "replies": []})
        self.db.execute("UPDATE jobs SET run_after=now() WHERE job_type='status'")
        jobs.schedule(self.db)
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.assertEqual(self.db.execute(
            "SELECT reply_state FROM source_progress WHERE mode='status' AND target='901'"
        ).fetchone()["reply_state"], "visible_only")
        self.assertEqual(
            self.db.execute("SELECT count(*) AS n FROM jobs WHERE job_type='status'").fetchone()[
                "n"
            ],
            1,
        )

    def test_two_simultaneous_writers_share_one_status_and_one_account(self):
        barrier = threading.Barrier(2, timeout=5)
        pid = "777444103353440"
        name = "dupe_test_442"

        def writer(link):
            with connect() as db:
                db.execute("SET LOCAL lock_timeout='5s'")
                barrier.wait()
                return crawl.enqueue(db, crawl.parse_batch(link))

        try:
            with ThreadPoolExecutor(2) as pool:
                results = list(
                    pool.map(
                        writer,
                        [
                            f"@{name}\nx.com/i/status/{pid}",
                            f"x.com/{name.upper()}/media\ntwitter.com/test/status/{pid}?v=3",
                        ],
                    )
                )
            self.assertEqual(sum(r["added"] for r in results), 1)
            self.assertEqual(sum(r["queued"] for r in results), 1)
            self.assertEqual(sum(r["duplicates"] for r in results), 2)
        finally:
            with connect() as db:
                db.execute(
                    "DELETE FROM jobs WHERE payload->>'id'=%s OR payload->>'handle'=%s", (pid, name)
                )
                db.execute("DELETE FROM targets WHERE handle=%s", (name,))
