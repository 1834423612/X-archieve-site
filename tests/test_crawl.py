from contextlib import nullcontext
from unittest import TestCase
from unittest.mock import patch

from worker.api import app
from worker.database import connect
from worker.ingest import exclude, queue
from worker.jobs import LostLease, claim, fence, schedule


class CrawlTests(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.enterContext(patch("worker.api.connect", return_value=nullcontext(self.db)))
        self.enterContext(patch.dict("os.environ", {"ARCHIVE_PAGE_INTERVAL": "7"}))
        self.client = app.test_client()

    def post(self, path, **body):
        return self.client.post("/api/" + path, json=body)

    def test_mixed_batch_validates_before_writes_and_omits_url_secrets(self):
        for bad in [
            "@case\nhttps://other.test/a/status/1",
            "https://x.com/home",
            "a\n" * 51,
            "",
            None,
            "https://user@x.com/a/status/1",
        ]:
            self.assertEqual(self.post("crawl", text=bad).status_code, 400)
        self.assertFalse(self.db.execute("SELECT 1 FROM targets").fetchone())
        exclude(self.db, "991")
        batch = (
            "https://x.com/a/status/910?s=secret\nhttps://twitter.com/b/status/910\n"
            "@Case\nhttps://x.com/case\nhttps://x.com/a/status/991\nhttps://x.com/i/web/status/920"
        )
        queued = self.post("crawl", text=batch)
        self.assertEqual(queued.status_code, 202)
        self.assertEqual(queued.json, {"queued": 2, "added": 1, "duplicates": 2, "excluded": 1})
        self.assertEqual(self.post("crawl", text=batch).json["queued"], 0)
        self.assertEqual(self.post("capture", url="https://x.com/a/status/920").status_code, 202)
        rows = self.db.execute(
            "SELECT payload,run_after<=now() AS due FROM jobs WHERE job_type='status' ORDER BY job_id"
        ).fetchall()
        self.assertEqual([r["payload"]["id"] for r in rows], ["910", "920"])
        self.assertNotIn("secret", str(rows))
        self.assertNotEqual(rows[0]["payload"]["scope"], rows[1]["payload"]["scope"])
        self.assertTrue(all(r["due"] for r in rows))

    def test_pause_revokes_live_lease_and_never_modifies_other_job_types(self):
        self.post("crawl", text="https://x.com/i/status/90")
        job = claim(self.db)
        self.assertTrue(job)
        path = "jobs/" + str(job["job_id"])
        self.assertEqual(self.post(path + "/pause").status_code, 200)
        with self.assertRaises(LostLease):
            fence(self.db, job)
        self.assertIsNone(claim(self.db))
        self.assertEqual(self.post(path + "/retry").status_code, 200)
        self.assertEqual(claim(self.db)["job_id"], job["job_id"])
        queue(self.db, "gc", "dummy", {})
        other = self.db.execute("SELECT job_id FROM jobs WHERE job_type='gc'").fetchone()["job_id"]
        self.assertEqual(self.post(f"jobs/{other}/pause").status_code, 409)

    def test_pause_and_resume_do_not_bypass_provider_cooldown_or_exclusion(self):
        queue(self.db, "status", "a", {"id": "817", "source": "fxembed"})
        row = self.db.execute("""UPDATE jobs SET state='paused',last_error_code='http_429',
                  run_after=now()+interval '1 hour' RETURNING job_id,run_after""").fetchone()
        path = f"jobs/{row['job_id']}"
        self.assertEqual(self.post(path + "/retry").status_code, 200)
        self.assertEqual(self.post(path + "/pause").status_code, 200)
        self.assertEqual(self.post(path + "/retry").status_code, 200)
        self.assertEqual(
            self.db.execute("SELECT run_after FROM jobs").fetchone()["run_after"], row["run_after"]
        )
        self.assertIsNone(claim(self.db))
        self.post(path + "/pause")
        exclude(self.db, "817")
        self.assertEqual(self.post(path + "/retry").status_code, 409)
        self.assertEqual(self.client.get("/api/crawl").json["jobs"], [])

    def test_target_sync_and_pause_preserve_checkpoint_and_avoid_parallel_runs(self):
        self.post("targets", handle="Case")
        self.assertEqual(self.post("targets/case/pause").status_code, 200)
        schedule(self.db)
        self.assertIsNone(claim(self.db))
        self.assertEqual(self.post("targets/case/sync").status_code, 409)
        self.assertEqual(self.post("targets/case/resume").status_code, 200)
        schedule(self.db)
        current = claim(self.db)
        self.assertEqual(self.post("targets/case/pause").status_code, 200)
        schedule(self.db)
        self.assertIsNone(claim(self.db))
        self.assertEqual(self.post("targets/case/resume").status_code, 200)
        schedule(self.db)
        self.assertEqual(claim(self.db)["payload"], current["payload"])
        self.assertEqual(self.post("targets/case/sync").status_code, 409)
        self.assertEqual(self.db.execute("SELECT count(*) n FROM jobs").fetchone()["n"], 1)

    def test_dashboard_filters_and_redacts_payload_and_cursor(self):
        queue(
            self.db,
            "status",
            "aa",
            {"id": "17", "scope": "item", "source": "fxembed", "private": "secret"},
        )
        self.db.execute("""INSERT INTO source_progress(scope,state,pages,cursor)
                        VALUES ('item:fxembed','page_budget',3,'secret-next')""")
        self.db.execute("UPDATE jobs SET state='paused',last_error_code='page_budget'")
        queue(self.db, "window", "bb", {"handle": "reader", "source": "twitterapi"})
        queue(self.db, "download", "cc", {})
        result = self.client.get("/api/crawl?filter=paused")
        self.assertEqual(result.status_code, 200)
        self.assertNotIn(b"secret", result.data)
        self.assertIn("no-store", result.headers["Cache-Control"])
        self.assertEqual(result.json["counts"], {"all": 2, "active": 1, "paused": 1, "done": 0, "partial": 0})
        (row,) = result.json["jobs"]
        self.assertEqual(
            [row[k] for k in ("target", "pages", "provider", "error")],
            ["17", 3, "fxembed", "page_budget"],
        )
        self.assertEqual(self.client.get("/api/crawl?filter=other").status_code, 400)
        self.assertEqual(
            self.client.get("/api/crawl", headers={"Origin": "https://other.test"}).status_code, 403
        )

    def test_private_and_partial_work_have_their_own_counts_before_paging(self):
        self.db.execute("""INSERT INTO targets(handle,source,state) VALUES
                       ('locked','fxembed','paused'),('public','fxembed','waiting')""")
        for key in ("locked", "public1", "public2", "public3"):
            queue(self.db, "timeline", key, {
                "source": "fxembed", "handle": "locked" if key == "locked" else "public", "scope": key,
            })
        self.db.execute("UPDATE jobs SET state='succeeded' WHERE dedupe_key LIKE 'public%'")
        self.db.execute("""UPDATE jobs SET state='paused', last_error_code='profile_protected'
                         WHERE dedupe_key='locked'""")
        self.db.execute("""INSERT INTO source_progress(scope,state,pages) VALUES
                ('public1:fxembed','media_only',1), ('public2:fxembed','posts_only',2),
                ('public3:fxembed','posts_only',3)""")
        for key in ("901", "902"):
            queue(self.db, "status", key, {"source": "fxembed", "id": key, "scope": key})
        self.db.execute("UPDATE jobs SET state='succeeded' WHERE job_type='status'")
        self.db.execute("""INSERT INTO source_progress(scope,state,reply_state,reported_replies)
                            VALUES ('901:fxembed','endpoint_exhausted','partial',11)""")
        result = self.client.get("/api/crawl?filter=partial").json
        self.assertEqual(result["counts"], {"active":0,"done":1,"partial":2,"paused":0,"all":3})
        self.assertEqual({j["target"] for j in result["jobs"]}, {"public","901"})
        self.assertEqual([t["handle"] for t in result["targets"]], ["public"])
        self.assertEqual([t["target"] for t in result["privateFx"]["targets"]], ["locked"])
        self.assertEqual([j["target"] for j in self.client.get("/api/crawl?filter=done").json["jobs"]], ["902"])
        self.assertEqual(self.client.get("/api/crawl?filter=paused").json["jobs"], [])
        self.db.execute("UPDATE source_progress SET state='recent_scan' WHERE scope='public3:fxembed'")
        self.assertEqual(self.client.get("/api/crawl").json["counts"]["partial"], 1)

    def test_partial_history_is_independent_of_latest_regular_timeline(self):
        for key in ("first", "latest", "older", "oldest"):
            queue(self.db, "timeline", key, {"handle": "example", "source": "fxembed", "scope": key,
                                             "backlog": key.startswith("old")})
            self.db.execute("INSERT INTO source_progress(scope,state,pages) VALUES(%s,'media_only',1)",
                            (key + ":fxembed",))
        self.db.execute("UPDATE jobs SET state='succeeded' WHERE job_type='timeline'")
        self.assertEqual(self.client.get("/api/crawl").json["counts"]["partial"], 3)
        self.db.execute("UPDATE source_progress SET state='recent_scan' WHERE scope='latest:fxembed'")
        self.assertEqual(self.client.get("/api/crawl").json["counts"]["partial"], 2)

    def test_dashboard_preserves_comment_boundaries_and_displays_provider_cooldown(self):
        queue(self.db, "status", "example", {"id": "19", "scope": "article", "source": "fxembed"})
        self.db.execute("""INSERT INTO source_progress(scope,state,pages,endpoint,reply_ids,
                direct_reply_ids,reported_replies,reply_state)
            VALUES ('article:fxembed','in_progress',1,'fxembed-v2-conversation',
               ARRAY['121','122','123'],ARRAY['121','122'],6,'partial')""")
        cooldown = self.db.execute("""INSERT INTO provider_cooldowns VALUES
          ('fxembed',now()+interval '1 hour') RETURNING retry_at""").fetchone()
        (row,) = self.client.get("/api/crawl").json["jobs"]
        self.assertEqual(
            [row[k] for k in ("replyCount", "directReplyCount", "reportedReplies", "replyState")],
            [3, 2, 6, "partial"],
        )
        self.assertEqual(row["runAfter"], cooldown["retry_at"].isoformat())
        self.assertNotIn("reply_ids", row)
        self.assertNotIn("direct_reply_ids", row)

    def test_pagination_includes_older_paused_tasks_and_clamps_after_changes(self):
        for index in range(32):
            queue(self.db, "status", str(index), {"id": str(index + 1), "source": "fxembed"})
        self.db.execute("UPDATE jobs SET state='paused'")
        result = self.client.get("/api/crawl?filter=paused&page=2").json
        self.assertEqual(result["counts"]["paused"], 32)
        self.assertEqual([item["target"] for item in result["jobs"]], ["2", "1"])
        for job in result["jobs"]:
            self.post(f"jobs/{job['id']}/retry")
        result = self.client.get("/api/crawl?filter=paused&page=2").json
        self.assertEqual(result["page"], 1)
        self.assertEqual(len(result["jobs"]), 30)
