"""One-time repair of public tasks paused by the former pool reader."""

from unittest import TestCase
from unittest.mock import patch

from worker import jobs, public_recovery
from worker.database import connect
from worker.ingest import ingest_page, queue
from worker.remote_state import mark_protected


class LegacyPoolRecovery(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)

    def seed(
        self,
        name,
        uid="7",
        *,
        observed=True,
        sweep=False,
        at="2026-12-28 03:14:59+00",
        cursor=None,
        reply=None,
        **extra,
    ):
        handle = extra.pop("handle", name)
        self.db.execute(
            """INSERT INTO targets(handle,user_id,source,state)
               VALUES (%s,%s,'fxembed',%s) ON CONFLICT DO NOTHING""",
            (handle, uid, "waiting" if sweep or reply else "paused"),
        )
        if reply:
            ingest_page(
                self.db,
                {
                    "posts": [
                        {
                            "id": reply,
                            "author": {"id": uid, "handle": handle},
                            "text": "root",
                        }
                    ]
                },
            )
            payload = {
                "replyQueue": True,
                "replyHandle": handle,
                "userId": uid,
                "id": reply,
            }
        else:
            payload = {"handle": handle, "anchorUserId": uid, "profileRoute": "media"}
            if sweep:
                payload.update(backlog=True, recoveryRoute="media")
        queue(
            self.db,
            "status" if reply else "timeline",
            name,
            dict(payload, source="fxembed", scope=name, **extra),
        )
        self.db.execute(
            """UPDATE jobs SET state='paused',last_error_code='http_403',attempts=5,
               created_at=%s,updated_at=%s WHERE dedupe_key=%s""",
            (at, at, name),
        )
        if observed:
            self.db.execute(
                """INSERT INTO queue_job_sources(job_id,source,requests,failed,limited,saved_pages,
                     added,last_at,last_route,last_status,last_ok)
                   SELECT job_id,'pool',1,1,0,0,0,updated_at,%s,200,false FROM jobs WHERE dedupe_key=%s""",
                ("conversation" if reply else "media", name),
            )
        if cursor:
            self.db.execute(
                "INSERT INTO source_progress(scope,cursor,pages,state) VALUES (%s,%s,2,'pending')",
                (name + ":fxembed", cursor),
            )

    def job(self, name):
        return self.db.execute(
            "SELECT * FROM jobs WHERE dedupe_key=%s", (name,)
        ).fetchone()

    def test_repair_once_preserves_both_cursors_and_later_provider_waits(self):
        ticket = "p1." + "a" * 60
        self.seed(
            "front",
            cursor="anonymous",
            pool={
                "uid": "7",
                "route": "media",
                "next": ticket,
                "paged": True,
                "holdUntil": 4000000000,
                "retryAt": 4000000001,
            },
        )
        self.seed(
            "older",
            handle="front",
            sweep=True,
            cursor="different",
            observed=False,
            at="2026-12-26 00:00+00",
        )
        self.db.execute("UPDATE jobs SET run_after=now()+interval '1 hour'")
        due = self.job("front")["run_after"]
        self.assertEqual(public_recovery.resume_legacy_forbidden(self.db), 2)
        self.assertEqual(public_recovery.resume_legacy_forbidden(self.db), 0)
        job = self.job("front")
        self.assertEqual(
            (job["state"], job["attempts"], job["last_error_code"]), ("ready", 0, None)
        )
        self.assertEqual(job["run_after"], due)
        self.assertTrue(job["payload"]["legacyForbiddenReview"])
        self.assertEqual(job["payload"]["checkpointOwner"], "7")
        pool = job["payload"]["pool"]
        self.assertEqual((pool["next"], pool["retryAt"]), (ticket, 4000000001))
        self.assertNotIn("listing", pool)
        self.assertNotIn("holdUntil", pool)
        self.assertEqual(
            self.db.execute("SELECT state FROM targets").fetchone()["state"], "syncing"
        )
        self.assertTrue(self.job("older")["payload"]["pool"]["paged"])
        self.assertEqual(
            self.db.execute(
                "SELECT cursor FROM source_progress WHERE scope='front:fxembed'"
            ).fetchone()["cursor"],
            "anonymous",
        )

    def test_old_public_replies_and_heads_skip_the_failed_pool_stage(self):
        self.seed("head")
        self.seed("reply", "8", reply="120")
        self.seed("excluded", "9", reply="121")
        self.db.execute("INSERT INTO exclusions(post_id) VALUES ('121')")
        self.assertEqual(public_recovery.resume_legacy_forbidden(self.db), 2)
        self.assertTrue(self.job("head")["payload"]["pool"]["listing"])
        self.assertTrue(self.job("reply")["payload"]["pool"]["status"])
        self.assertEqual(self.job("reply")["payload"]["checkpointOwner"], "8")
        self.assertEqual(self.job("excluded")["state"], "paused")
        mark_protected(self.db, "7", "head")
        task = jobs.claim(self.db, lane="source")
        self.assertEqual(task["dedupe_key"], "head")
        self.assertTrue(jobs.checkpoint_stopped(self.db, task))

    @patch("worker.pool_client.enabled", return_value=True)
    def test_pre_metrics_ticket_is_deferred_and_only_the_pool_can_use_it(
        self, _enabled
    ):
        self.seed("head")
        ticket = "p1." + "a" * 60
        self.seed(
            "old",
            "8",
            sweep=True,
            observed=False,
            at="2026-12-26 00:00+00",
            cursor="guest",
            pool={
                "uid": "8",
                "route": "media",
                "next": ticket,
                "holdUntil": 4000000000,
                "paged": True,
            },
        )
        self.assertEqual(public_recovery.resume_legacy_forbidden(self.db), 2)
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.db.execute(
            "UPDATE jobs SET payload=payload#-'{pool,retryAt}' WHERE dedupe_key='old'"
        )
        job = jobs.claim(self.db, lane="pool")
        self.assertEqual(job["dedupe_key"], "old")
        self.assertEqual(job["payload"]["pool"]["next"], ticket)
        self.assertEqual(
            self.db.execute("SELECT cursor FROM source_progress").fetchone()["cursor"],
            "guest",
        )

    def test_only_unreviewed_old_pool_failures_or_pre_metrics_sweeps(self):
        self.seed("new", at="2026-12-28 03:15:00+00")
        self.seed("manual", "8")
        self.seed("seen", "9", legacyForbiddenReview=True)
        self.seed("unknown", "10", observed=False, at="2026-12-25 00:00+00")
        self.seed("denied", "11")
        self.seed("gap", "12", observed=False, sweep=True)
        self.seed("stale", "13")
        self.db.execute(
            "UPDATE jobs SET last_error_code='manual_pause' WHERE dedupe_key='manual'"
        )
        self.db.execute(
            "UPDATE queue_job_sources SET last_status=403 WHERE job_id=%s",
            (self.job("denied")["job_id"],),
        )
        self.db.execute(
            "UPDATE queue_job_sources SET last_at=last_at-interval '2 minutes' WHERE job_id=%s",
            (self.job("stale")["job_id"],),
        )
        self.assertEqual(public_recovery.resume_legacy_forbidden(self.db), 0)

    def test_owner_pause_scope_and_supersession_guards(self):
        self.seed("disabled")
        self.seed("private", "8", privateUid="8")
        self.seed("changed", "9")
        self.seed("locked", "10")
        self.seed("superseded", "11")
        self.seed("newer", "11", handle="superseded", at="2026-12-28 03:16+00")
        self.seed("copied", "12", sweep=True, cursor="same")
        self.seed("owner", "12", handle="copied", sweep=True, cursor="same")
        self.db.execute("UPDATE targets SET state='disabled' WHERE handle='disabled'")
        self.db.execute("UPDATE targets SET user_id='77' WHERE handle='changed'")
        self.db.execute("UPDATE jobs SET state='ready' WHERE dedupe_key='owner'")
        mark_protected(self.db, "10", "locked")
        self.assertEqual(public_recovery.resume_legacy_forbidden(self.db), 0)
        self.assertEqual(
            self.db.execute(
                "SELECT count(*) AS n FROM targets WHERE state='syncing'"
            ).fetchone()["n"],
            0,
        )
