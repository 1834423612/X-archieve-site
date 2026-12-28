"""The pool lane shares public leases, never another provider's conversation cursor."""

from unittest import TestCase
from unittest.mock import patch

from psycopg.types.json import Jsonb

from worker import jobs
from worker.database import connect
from worker.ingest import ingest_page, queue


class PoolClaimTests(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.enterContext(
            patch.dict(
                "os.environ", {"FXEMBED_SECONDARY_ORIGIN": "https://mirror.example.org"}
            )
        )
        self.enabled = self.enterContext(
            patch("worker.pool_client.enabled", return_value=True)
        )

    def take(self):
        return jobs.claim(self.db, lane="pool")

    def timeline(self, handle="reader", uid="9", **payload):
        self.db.execute(
            "INSERT INTO targets(handle,user_id,state,source) VALUES (%s,%s,'syncing','fxembed')",
            (handle, uid),
        )
        queue(
            self.db,
            "timeline",
            handle,
            {"handle": handle, "scope": handle, "source": "fxembed", **payload},
        )

    def status(self, pid="20", **payload):
        queue(
            self.db,
            "status",
            pid,
            {"id": pid, "scope": pid, "source": "fxembed", **payload},
        )

    def test_first_pages_are_independent_for_bound_timeline_but_never_for_status(self):
        self.status()
        self.timeline(profileRoute="replies", anchorUserId="9")
        self.db.execute("""INSERT INTO source_progress(scope,cursor,state,pages)
            VALUES ('20:fxembed','foreign','in_progress',2),('reader:fxembed','guest','in_progress',4)""")
        self.db.execute(
            """UPDATE jobs SET run_after=now()+interval '1 hour',attempts=2,last_error_code='http_500'"""
        )
        job = self.take()
        self.assertEqual(job["job_type"], "timeline")
        self.assertTrue(job["lease_owner"].startswith("pool-"))
        self.assertEqual(job["attempts"], 2)
        self.db.execute("UPDATE source_progress SET cursor=NULL")
        self.assertIsNone(self.take())
        self.db.execute("UPDATE source_progress SET pages=0 WHERE scope='20:fxembed'")
        post = self.take()
        self.assertEqual(post["job_type"], "status")
        self.assertEqual(post["attempts"], 3)

    def test_independent_profile_listing_and_status_attempts(self):
        self.db.execute(
            "INSERT INTO targets(handle,source) VALUES ('reader','fxembed')"
        )
        jobs.schedule(self.db)
        first = self.take()
        self.assertIsNotNone(first)
        self.assertIsNone(first["payload"]["userId"])
        jobs.release(self.db, first, "ready")
        self.db.execute(
            """UPDATE jobs SET payload=payload||'{"pool":{"profile":true}}'"""
        )
        self.assertIsNone(self.take())
        self.db.execute("UPDATE targets SET user_id='9'")
        second = self.take()
        self.assertEqual(first["job_id"], second["job_id"])
        jobs.release(self.db, second, "ready")
        self.db.execute(
            """UPDATE jobs SET payload=payload||'{"pool":{"profile":true,"listing":true}}'"""
        )
        self.status(pool={"status": True})
        self.assertIsNone(self.take())
        self.assertIsNotNone(jobs.claim(self.db, lane="source"))
        self.assertIsNotNone(jobs.claim(self.db, lane="mirror"))

    def test_unavailable_holds_and_unsafe_scopes_never_claim(self):
        self.timeline("locked", "8")
        self.timeline("unknown", None)
        self.timeline("wrong", "9", anchorUserId="8")
        self.timeline("article", "10", profileRoute="articles")
        self.timeline("anchor", "11", anchorPostId="12")
        self.timeline("disabled", "12")
        self.db.execute("UPDATE targets SET state='disabled' WHERE handle='disabled'")
        self.db.execute(
            "INSERT INTO protected_authors(user_id,handle) VALUES ('8','locked')"
        )
        self.db.execute(
            "INSERT INTO remote_accounts(handle,reason) VALUES ('unknown','protected')"
        )
        self.db.execute("INSERT INTO exclusions(post_id) VALUES ('26')")
        for pid, payload in enumerate(
            [
                {"userId": "8"},
                {"userId": "12"},
                {"mark": "liked"},
                {"privateUid": "13"},
                {"mirrorCursor": True},
                {"replyQueue": True},
                {},
                {"source": "archive"},
            ],
            20,
        ):
            self.status(str(pid), **payload)
        self.assertIsNone(self.take())

    def test_honors_cooldowns_disabled_lane_and_manual_deferrals(self):
        self.status()
        self.enabled.return_value = False
        self.assertIsNone(self.take())
        self.enabled.return_value = True
        self.db.execute(
            "INSERT INTO provider_cooldowns VALUES ('fxembed_pool', now()+interval '1 hour')"
        )
        self.assertIsNone(self.take())
        self.db.execute(
            "INSERT INTO provider_cooldowns VALUES ('fxembed', now()+interval '1 hour')"
        )
        self.db.execute("DELETE FROM provider_cooldowns WHERE provider='fxembed_pool'")
        self.db.execute(
            "INSERT INTO public_target_holds VALUES ('fxembed','post:20',now()+interval '1 hour')"
        )
        self.assertIsNone(self.take())
        self.db.execute("DELETE FROM public_target_holds")
        for code in (
            "http_401",
            "http_403",
            "post_login_required",
            "http_429",
            "manual_pause",
            "http_404",
        ):
            self.db.execute("UPDATE jobs SET last_error_code=%s", (code,))
            self.assertIsNone(self.take(), code)
        self.db.execute(
            "UPDATE jobs SET run_after=now()+interval '1 day', last_error_code=NULL"
        )
        self.assertIsNone(self.take())
        self.db.execute("UPDATE jobs SET last_error_code='ReadTimeoutError'")
        self.assertIsNotNone(self.take())

    def test_already_checked_stage_does_not_duplicate_work_across_recent_jobs(self):
        self.timeline(profileRoute="statuses", pool={"listing": True})
        self.status(pool={"status": True})
        for job_type, key, payload in (
            ("timeline", "again", {"handle": "reader", "profileRoute": "statuses"}),
            ("status", "again", {"id": "20"}),
        ):
            queue(self.db, job_type, key, {"source": "fxembed", **payload})
        self.assertIsNone(self.take())
        queue(
            self.db,
            "timeline",
            "media",
            {"source": "fxembed", "handle": "reader", "profileRoute": "media"},
        )
        self.assertEqual(self.take()["dedupe_key"], "media")
        self.db.execute(
            "UPDATE jobs SET updated_at=now()-interval '20 minutes' WHERE payload ? 'pool'"
        )
        self.assertEqual(self.take()["payload"]["id"], "20")

    def test_public_reply_must_still_belong_to_this_active_target(self):
        self.timeline()
        self.db.execute("UPDATE jobs SET state='succeeded'")
        self.status(replyQueue=True, userId="9", replyHandle="reader")
        self.assertIsNone(self.take())
        self.db.execute("INSERT INTO users(user_id) VALUES ('9')")
        self.db.execute("INSERT INTO posts(post_id,author_user_id) VALUES ('20','9')")
        self.assertIsNone(self.take())
        self.db.execute(
            "UPDATE jobs SET payload=%s WHERE job_type='status'",
            (Jsonb({"id": "20", "source": "fxembed"}),),
        )
        self.db.execute(
            "INSERT INTO remote_posts(post_id,reason) VALUES ('20','deleted')"
        )
        self.assertIsNone(self.take())
        self.db.execute("UPDATE remote_posts SET resolved_at=now()")
        self.assertEqual(self.take()["payload"]["id"], "20")

    def test_reply_claim_uses_the_public_root_and_respects_the_shared_owner_lease(self):
        self.timeline()
        ingest_page(
            self.db,
            {
                "posts": [
                    {
                        "id": "20",
                        "text": "hello",
                        "author": {"id": "9", "handle": "reader"},
                    }
                ]
            },
        )
        self.status(replyQueue=True, userId="9", replyHandle="reader")
        first = jobs.claim(self.db, lane="source")
        self.assertEqual(first["job_type"], "timeline")
        self.assertIsNone(self.take())
        jobs.release(self.db, first, "succeeded")
        self.db.execute("""INSERT INTO private_fx_progress(job_id,kind,subject,author_uid)
            VALUES (83,'status','20','9')""")
        self.db.execute("INSERT INTO private_fx_items(job_id,post_id) VALUES (83,'20')")
        self.assertIsNone(self.take())
        self.db.execute("DELETE FROM private_fx_items")
        self.assertTrue(self.take()["payload"]["replyQueue"])

    def test_eligible_old_retry_precedes_fresh_work_and_expired_final_lease_is_retired(
        self,
    ):
        self.status()
        self.timeline()
        self.db.execute("""UPDATE jobs SET updated_at=now()-interval '30 minutes',
            last_error_code='http_408',run_after=now()+interval '10 minutes',
            attempts=max_attempts-1 WHERE job_type='status'""")
        self.assertEqual(self.take()["job_type"], "status")
        self.db.execute(
            "UPDATE jobs SET lease_until=now()-interval '1 second' WHERE state='leased'"
        )
        self.assertEqual(self.take()["job_type"], "timeline")
        self.assertEqual(
            self.db.execute(
                "SELECT state FROM jobs WHERE job_type='status'"
            ).fetchone()["state"],
            "dead_letter",
        )

    def test_renamed_handle_cannot_duplicate_the_same_stable_owner_and_tab(self):
        self.timeline("newname", "9", anchorUserId="9")
        queue(
            self.db,
            "timeline",
            "old",
            {
                "source": "fxembed",
                "handle": "oldname",
                "anchorUserId": "9",
                "pool": {"listing": True},
            },
        )
        self.db.execute("UPDATE jobs SET state='succeeded' WHERE dedupe_key='old'")
        self.assertIsNone(self.take())
