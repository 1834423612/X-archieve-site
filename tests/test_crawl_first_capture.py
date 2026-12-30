"""Interactive submissions must become claimable in their own transaction."""

import os
from contextlib import contextmanager, nullcontext
from unittest import TestCase
from unittest.mock import patch

from worker import api, crawl, jobs
from worker.database import connect
from worker.ingest import FIRST_CAPTURE


class FirstCapture(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.enterContext(
            patch("worker.api.connect", return_value=nullcontext(self.db))
        )
        self.enterContext(patch.dict(os.environ, ARCHIVE_PAGE_INTERVAL="60"))
        self.client = api.app.test_client()
        self.wake = self.enterContext(patch("worker.queue_wakeup.notify"))

    def test_mixed_batch_is_ready_and_wakes_once_after_commit(self):
        events = []

        @contextmanager
        def transaction():
            yield self.db
            events.append("commit")

        self.wake.side_effect = lambda **kwargs: events.append("notify")
        batch = {"text": "@alpha\nx.com/i/status/51\n@beta\nx.com/i/status/52"}
        with patch("worker.api.connect", side_effect=transaction):
            self.assertEqual(
                self.client.post("/api/crawl", json=batch).status_code, 202
            )
            self.assertEqual(
                self.client.post("/api/crawl", json=batch).json["duplicates"], 4
            )
        self.assertEqual(events, ["commit", "notify", "commit"])
        self.wake.assert_called_once_with(batch_size=4)
        rows = self.db.execute(
            "SELECT payload,priority,state,run_after<=now() AS due FROM jobs"
        ).fetchall()
        self.assertEqual(len(rows), 4)
        self.assertEqual(len({r["payload"]["scope"] for r in rows}), 4)
        for row in rows:
            self.assertEqual(
                (row["priority"], row["state"], row["due"]),
                (FIRST_CAPTURE, "ready", True),
            )
        self.assertEqual(
            self.db.execute("SELECT DISTINCT state FROM targets").fetchall(),
            [{"state": "syncing"}],
        )
        jobs.schedule(self.db)
        self.assertEqual(
            self.db.execute("SELECT count(*) AS n FROM jobs").fetchone()["n"], 4
        )

    def test_new_anchor_and_hint_on_unclaimed_head_reuse_one_job_each(self):
        self.client.post("/api/targets", json={"handle": "alpha"})
        for name, pid in (("alpha", "11"), ("beta", "12")):
            result = self.client.post(
                "/api/crawl", json={"text": name, "anchorPostId": pid}
            ).json
            self.assertEqual(result["duplicates"], 0)
            again = self.client.post(
                "/api/crawl", json={"text": name, "anchorPostId": "13"}
            )
            self.assertEqual(again.json["duplicates"], 1)
        rows = self.db.execute(
            "SELECT payload->>'anchorPostId' AS pid,priority FROM jobs ORDER BY job_id"
        ).fetchall()
        self.assertEqual(
            rows,
            [
                {"pid": "11", "priority": FIRST_CAPTURE},
                {"pid": "12", "priority": FIRST_CAPTURE},
            ],
        )
        self.assertEqual(self.wake.call_count, 3)

    def test_first_capture_is_not_reapplied_on_resume_refresh_or_anchor_retry(self):
        self.client.post("/api/capture", json={"url": "x.com/i/status/11"})
        self.wake.assert_called_once_with(batch_size=1)
        self.client.post("/api/crawl", json={"text": "alpha\nbeta"})
        self.assertTrue(crawl.control_target(self.db, "alpha", "pause"))
        self.assertTrue(crawl.control_target(self.db, "alpha", "resume"))
        self.db.execute("UPDATE jobs SET state='succeeded' WHERE job_type='status'")
        self.client.post(
            "/api/crawl", json={"text": "x.com/i/status/11", "refresh": True}
        )
        self.db.execute("UPDATE targets SET state='paused' WHERE handle='beta'")
        self.db.execute(
            "UPDATE jobs SET state='paused',last_error_code='http_404' WHERE payload->>'handle'='beta'"
        )
        self.assertEqual(
            crawl.enqueue_anchor(self.db, [("handle", "beta")], "14")["queued"], 1
        )
        rows = self.db.execute(
            "SELECT priority FROM jobs WHERE state='ready'"
        ).fetchall()
        self.assertEqual(rows, [{"priority": 100}] * 3)

    def test_pending_binding_only_wakes_on_approval(self):
        member, admin = [
            self.db.execute(
                "INSERT INTO site_users(username,password_hash) VALUES (%s,'test-only') RETURNING id",
                (name,),
            ).fetchone()["id"]
            for name in ("member", "boss")
        ]
        path = "/api/personal/bindings"
        with (
            patch.dict(os.environ, ARCHIVE_REQUIRE_LOGIN="1"),
            patch("worker.site_auth.current_user") as user,
        ):
            user.return_value = {
                "id": member,
                "role": "user",
                "canCaptureAccount": False,
            }
            row = self.client.post(path, json={"handle": "author"}).json["items"][0]
            self.wake.assert_not_called()
            user.return_value = {"id": admin, "role": "admin"}
            self.assertEqual(
                self.client.post(
                    path, json={"id": row["id"], "approve": True}
                ).status_code,
                200,
            )
            self.wake.assert_called_once_with(batch_size=1)
        self.assertEqual(
            self.db.execute("SELECT priority FROM jobs").fetchone()["priority"],
            FIRST_CAPTURE,
        )

    def test_rollback_and_duplicate_do_not_signal_consumers(self):
        from psycopg import OperationalError

        @contextmanager
        def rejected():
            with self.db.transaction(force_rollback=True):
                yield self.db
                raise OperationalError("commit rejected")

        with patch("worker.api.connect", side_effect=rejected):
            self.assertEqual(
                self.client.post("/api/targets", json={"handle": "alpha"}).status_code,
                503,
            )
        self.wake.assert_not_called()
        self.assertFalse(self.db.execute("SELECT FROM jobs").fetchone())
        self.assertFalse(self.db.execute("SELECT FROM targets").fetchone())

    def test_an_anchor_cannot_change_a_claimed_job(self):
        self.client.post("/api/targets", json={"handle": "alpha"})
        claimed = jobs.claim(self.db, lane="source")
        self.assertEqual(claimed["job_type"], "timeline")
        self.assertEqual(
            self.client.post(
                "/api/crawl", json={"text": "alpha", "anchorPostId": "91"}
            ).json["duplicates"],
            1,
        )
        self.assertEqual(
            self.db.execute("SELECT payload FROM jobs").fetchall(),
            [{"payload": claimed["payload"]}],
        )
        self.wake.assert_called_once_with(batch_size=1)
