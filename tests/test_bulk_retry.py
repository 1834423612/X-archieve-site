"""Bulk retry is a public queue operation, never a grant or a new archive request."""

from contextlib import nullcontext
from unittest import TestCase
from unittest.mock import patch

from worker import jobs
from worker.api import app
from worker.database import connect
from worker.ingest import ingest_page, queue
from worker.remote_state import mark_protected


class BulkRetry(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.enterContext(
            patch("worker.api.connect", return_value=nullcontext(self.db))
        )
        self.client = app.test_client()

    def retry(self):
        result = self.client.post("/api/jobs/retry-pending", json={})
        self.assertEqual(result.status_code, 202)
        return result.json["queued"]

    def seed(self, key, code="http_500", state="paused", **payload):
        mode = "timeline" if "handle" in payload else "status"
        if mode == "timeline":
            self.db.execute(
                """INSERT INTO targets(handle,source,user_id,state) VALUES (%s,'fxembed',%s,%s)
                   ON CONFLICT DO NOTHING""",
                (
                    payload["handle"],
                    payload.get("anchorUserId"),
                    "waiting" if payload.get("backlog") else state,
                ),
            )
        else:
            payload.setdefault("id", key)
        queue(self.db, mode, key, {"scope": key, "source": "fxembed", **payload})
        row = self.db.execute(
            """UPDATE jobs SET last_error_code=%s,state=%s,attempts=max_attempts,
               updated_at='2026-12-27 10:00+00' WHERE dedupe_key=%s RETURNING job_id""",
            (code, state, key),
        ).fetchone()
        return row["job_id"]

    def job(self, key):
        return self.db.execute(
            "SELECT * FROM jobs WHERE dedupe_key=%s", (key,)
        ).fetchone()

    def test_all_pages_only_once_without_creating_jobs(self):
        codes = [
            "http_401",
            "http_403",
            "http_503",
            "http_599",
            "source_unconfirmed",
            "issuer_retry",
            "ReadTimeoutError",
            "lease_expired",
        ]
        for i in range(37):
            self.seed(
                str(i + 1), codes[i % len(codes)], "paused" if i % 2 else "dead_letter"
            )
        self.assertEqual(self.retry(), 37)
        self.assertEqual(self.retry(), 0)
        rows = self.db.execute("SELECT * FROM jobs").fetchall()
        self.assertEqual(len(rows), 37)
        self.assertTrue(
            all(
                j["state"] == "ready" and not j["attempts"] and not j["last_error_code"]
                for j in rows
            )
        )

    def test_disallows_manual_private_unsupported_and_ambiguous_replays(self):
        for i, code in enumerate(
            (
                "manual_pause",
                "profile_protected",
                "post_login_required",
                "sources_forbidden",
                "pool_restricted",
                "post_deleted",
                "http_404",
                "http_410",
                "http_402",
                "reply_scope_changed",
                "merged_sweep",
                "timeline_owner_mismatch",
            ),
            1,
        ):
            self.seed(str(i), code)
        self.seed("13", privateUid="123")
        self.seed("14", source="twitterapi")
        self.seed("15", mark=True)
        self.seed("16", state="succeeded")
        self.seed("17", state="ready")
        self.seed("18", code="http_403")
        self.db.execute(
            "UPDATE jobs SET updated_at='2026-12-28 03:15+00' WHERE dedupe_key='18'"
        )
        self.seed("19")
        self.db.execute("INSERT INTO exclusions(post_id) VALUES ('19')")
        self.seed("20", loginRequired=True)
        self.seed(
            "21", code="http_403", publicReview={"denied": ["fxembed", "fxembed_pool"]}
        )
        self.seed("22", handle="paused")
        self.db.execute("UPDATE targets SET state='disabled' WHERE handle='paused'")
        self.seed("23", handle="changed", anchorUserId="83")
        self.db.execute("UPDATE targets SET user_id='84' WHERE handle='changed'")
        self.seed("24", handle="locked", anchorUserId="85")
        mark_protected(self.db, "85", "locked")
        self.seed("25", handle="gone")
        self.db.execute("DELETE FROM targets WHERE handle='gone'")
        self.assertEqual(self.retry(), 0)

    def test_skip_already_owned_or_superseded_tasks_and_private_records(self):
        self.seed("old", id="11")
        self.seed("new", id="11", state="succeeded")
        self.seed("active", id="12", state="ready")
        self.seed("later", id="12")
        self.seed("older", handle="reader")
        self.seed("stopped", "manual_pause", handle="reader")
        self.seed(
            "copy",
            handle="sweep",
            anchorUserId="32",
            backlog=True,
            recoveryRoute="media",
        )
        self.seed(
            "owner",
            state="ready",
            handle="sweep",
            anchorUserId="32",
            backlog=True,
            recoveryRoute="media",
        )
        ingest_page(
            self.db,
            {
                "posts": [
                    {
                        "id": "33",
                        "author": {"id": "44", "handle": "team"},
                        "text": "post",
                    }
                ]
            },
        )
        self.db.execute("""INSERT INTO private_fx_progress(job_id,kind,subject,author_uid)
                           VALUES (600,'status','33','44')""")
        self.db.execute(
            "INSERT INTO private_fx_items(job_id,post_id) VALUES (600,'33')"
        )
        self.seed("33")
        self.assertEqual(self.retry(), 0)

    def test_private_subject_hidden_from_dashboard_cannot_resume_via_another_job(self):
        self.seed("login", "profile_login_required", handle="known", anchorUserId="91")
        self.seed("other", "http_401", handle="old_alias", anchorUserId="91")
        self.seed("44", userId="91")
        job_id = self.seed("45")
        self.db.execute(
            """INSERT INTO private_fx_runs(job_id,owner_hash,code_tag,session_tag,kind,subject,observed_at,state,listing)
               VALUES (%s,'fixture','local','test','status','45',now(),'waiting','status')""",
            (job_id,),
        )
        self.assertEqual(self.retry(), 0)

    def test_does_not_allow_client_to_select_tasks_or_change_scope(self):
        self.seed("99")
        path = "/api/jobs/retry-pending"
        self.assertEqual(
            self.client.post(path, json={"includePrivate": True}).status_code, 400
        )
        self.assertEqual(
            self.client.post(
                path, json={}, headers={"Origin": "https://other.example"}
            ).status_code,
            403,
        )
        self.assertEqual(self.job("99")["state"], "paused")

    def test_restart_keeps_waits_cursor_and_clears_only_transient_routing(self):
        self.seed(
            "root",
            "http_401",
            handle="reader",
            anchorUserId="22",
            checkpointOwner="22",
            pool={
                "next": "p1." + "x" * 60,
                "route": "media",
                "uid": "22",
                "holdUntil": 4000000000,
            },
            publicHandoff={"failed": "fxembed"},
        )
        self.seed(
            "child",
            "http_429",
            handle="reader",
            anchorUserId="22",
            backlog=True,
            recoveryRoute="statuses",
        )
        self.db.execute("""INSERT INTO source_progress(scope,cursor,state,pages)
                          VALUES ('root:fxembed','head','in_progress',3),('child:fxembed','tail','in_progress',4)""")
        self.db.execute("UPDATE jobs SET run_after=now()+interval '1 hour'")
        self.db.execute(
            "INSERT INTO provider_cooldowns VALUES ('fxembed',now()+interval '2 hours')"
        )
        due = self.job("child")["run_after"]
        self.assertEqual(self.retry(), 2)
        self.assertEqual(self.job("child")["run_after"], due)
        payload = self.job("root")["payload"]
        self.assertEqual(payload["pool"]["next"], "p1." + "x" * 60)
        self.assertNotIn("holdUntil", payload["pool"])
        self.assertNotIn("publicHandoff", payload)
        self.assertEqual(payload["checkpointOwner"], "22")
        self.assertEqual(
            self.db.execute("SELECT state FROM targets").fetchone()["state"], "syncing"
        )
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.assertEqual(
            self.db.execute("SELECT sum(pages) AS n FROM source_progress").fetchone()[
                "n"
            ],
            7,
        )
        self.assertTrue(self.db.execute("SELECT FROM provider_cooldowns").fetchall())
