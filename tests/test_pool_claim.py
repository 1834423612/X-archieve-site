"""The pool lane shares public leases, never another provider's conversation cursor."""

from datetime import UTC, datetime, timedelta
from unittest import TestCase
from unittest.mock import patch

from psycopg.types.json import Jsonb

from worker import jobs, provider_limit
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

    def test_internal_error_reports_only_worker_locations_and_keeps_the_real_retry(self):
        from contextlib import nullcontext

        self.status("428545177")
        job = self.take()
        self.enterContext(patch("worker.jobs._take_job", return_value=(job, None)))
        self.enterContext(patch("worker.jobs.connect", return_value=nullcontext(self.db)))
        self.enterContext(patch("worker.jobs._page_pipeline", return_value=nullcontext()))
        self.enterContext(patch("worker.jobs.process", side_effect=TypeError("secret-token\\nBearer SECRET")))
        with self.assertLogs("worker.jobs", level="WARNING") as logs:
            self.assertTrue(jobs.tick(lane="pool"))
        self.assertEqual(len(logs.records), 1)
        record = logs.records[0]
        self.assertIsNone(record.exc_info)
        self.assertRegex(record.getMessage(), r"^Job [0-9]+ TypeError at worker\.jobs:[0-9]+$")
        result = self.db.execute("SELECT state,last_error_code,attempts FROM jobs WHERE job_id=%s",
                                 (job["job_id"],)).fetchone()
        self.assertEqual(result, {"state": "ready", "last_error_code": "TypeError", "attempts": 1})

    def test_pool_history_is_materialized_once_per_claim(self):
        class Trace:
            def execute(inner, stmt, args=()):
                text = stmt if isinstance(stmt, str) else stmt.as_string(self.db)
                if "candidate AS (" in text:
                    self.assertIn("recent AS MATERIALIZED", text)
                return self.db.execute(stmt, args)
        self.assertIsNone(jobs.claim(Trace(), lane="pool"))

    def test_bulk_claim_fills_only_idle_slots_and_fences_parallel_owners(self):
        for uid in range(1, 10):
            self.timeline(handle=f"reader{uid}", uid=str(uid), anchorUserId=str(uid))
        self.db.execute("UPDATE targets SET state='disabled' WHERE handle='reader9'")
        self.db.execute("UPDATE jobs SET payload=payload||'{\"forceNext\":\"single\"}' WHERE payload->>'handle'='reader8'")
        self.db.execute("UPDATE jobs SET payload=payload||'{\"privateUid\":\"7\"}' WHERE payload->>'handle'='reader7'")
        for pid in range(11, 23):
            self.status(str(pid), userId="8", replyHandle="reader8")
        batch = jobs.claim(self.db, lane="pool", pool_slots=6)
        self.assertEqual(len(batch), 6)
        self.assertEqual(len({j["lease_owner"] for j in batch}), 6)
        for j in batch:
            self.assertTrue(j["lease_owner"].startswith("pool-"))
            self.assertEqual(j["attempts"], 0)
            self.assertNotIn("forceNext", j["payload"])
        handles = {j["payload"]["handle"] for j in batch}
        self.assertEqual(len(handles), 6)
        self.assertIn("reader8", handles)
        rest = jobs.claim(self.db, lane="pool", pool_slots=2)
        self.assertEqual(len(rest), 1)
        self.assertEqual(handles | {rest[0]["payload"]["handle"]}, {f"reader{i}" for i in (1,2,3,4,5,6,8)})
        self.assertIsNone(self.take())

    def test_source_batch_uses_the_same_lease_owner_and_probe_fences(self):
        self.db.execute("""INSERT INTO timeline_health(source,route,pagination,retry_at)
                            VALUES ('official','replies',false,now()-interval '1 second')""")
        for uid in range(1, 5):
            self.timeline("test" + str(uid), str(uid), profileRoute="replies", anchorUserId=str(uid))
        self.timeline("older", "85", profileRoute="media")
        self.status("888", userId="85")
        self.status("889", userId="86", replyHandle="older")
        self.status("890", userId="87", scope="older")
        self.status("891", userId="88")
        batch = jobs.claim(self.db, lane="source", source_slots=8, shared_claim=True)
        self.assertEqual(len(batch), 3)
        self.assertEqual(len({row["lease_owner"] for row in batch}), 3)
        self.assertTrue(all(row["attempts"] == 1 for row in batch))
        self.assertEqual(sum(row["payload"].get("profileRoute") == "replies" for row in batch), 1)
        self.assertTrue({"older", "891"} <= {row["dedupe_key"] for row in batch})
        self.assertFalse(jobs.claim(self.db, lane="source", source_slots=8))
        self.db.execute("DELETE FROM timeline_health")
        self.assertEqual(len(jobs.claim(self.db, lane="source", source_slots=8)), 3)

    def test_source_batch_requires_source_lane_and_bounded_capacity(self):
        for lane, count in (("pool", 2), ("all", 2), ("source", 0), ("source", 9)):
            with self.assertRaises(ValueError):
                jobs.claim(self.db, lane=lane, source_slots=count)

    def test_pool_claim_respects_the_entire_worker_bound(self):
        for pid in range(301, 334):
            self.status(str(pid))
        picked = jobs.claim(self.db, lane="pool", pool_slots=32)
        self.assertEqual(len(picked), 32)
        self.assertEqual(len({job["job_id"] for job in picked}), 32)
        with self.assertRaises(ValueError):
            jobs.claim(self.db, lane="pool", pool_slots=33)
        self.assertEqual(len(jobs.claim(self.db, lane="pool", pool_slots=32)), 1)

    def test_recovering_operation_reserves_one_real_job_across_claimants(self):
        for pid in range(601, 616):
            self.status(str(pid))
        for pid in range(701, 706):
            self.status(str(pid), capturePolicy={"comments": False})
        self.db.execute("""INSERT INTO provider_cooldowns
            VALUES ('fxembed_pool:pace:conversation',now()-interval '1 second')""")
        group = jobs.claim(self.db, lane="pool", pool_slots=12)
        roots = [j for j in group if int(j["payload"]["id"]) >= 700]
        threads = [j for j in group if int(j["payload"]["id"]) < 700]
        self.assertEqual(len(roots), 5)
        self.assertEqual(len(threads), 1)
        self.assertIsNone(self.take())
        self.assertEqual(jobs.claim(self.db, lane="pool", pool_slots=12), [])
        self.assertTrue(jobs.claim(self.db, lane="source"))
        self.db.execute("UPDATE jobs SET state='succeeded',lease_owner=NULL,lease_until=NULL WHERE job_id=%s",
                        (threads[0]["job_id"],))
        self.assertEqual(len(jobs.claim(self.db, lane="pool", pool_slots=12)), 1)
        self.db.execute("UPDATE provider_cooldowns SET retry_at=now()-interval '1 minute'")
        self.assertEqual(len(jobs.claim(self.db, lane="pool", pool_slots=12)), 12)

    def test_busy_route_reopens_in_steps_without_bursting_or_holding_other_routes(self):
        for pid in range(1000, 1047):
            self.status(str(pid))
        for pid in range(1050, 1055):
            self.status(str(pid), capturePolicy={"comments": False})
        self.db.execute("""INSERT INTO provider_cooldowns VALUES
            ('fxembed_pool:pace:conversation',now()-interval '16 seconds'),
            ('fxembed_pool:conversation',now()-interval '26 seconds')""")
        batch = jobs.claim(self.db, lane="pool", pool_slots=32)
        self.assertEqual(sum("capturePolicy" in j["payload"] for j in batch), 5)
        self.assertEqual(len(batch), 7)
        self.assertIsNone(self.take())
        self.assertEqual(jobs.claim(self.db, lane="pool", pool_slots=32), [])
        self.db.execute("UPDATE provider_cooldowns SET retry_at=now()-interval '32 seconds'")
        self.assertEqual(len(jobs.claim(self.db, lane="pool", pool_slots=32)), 2)
        self.assertIsNone(self.take())
        self.assertIsNotNone(jobs.claim(self.db, lane="source"))
        self.db.execute("UPDATE provider_cooldowns SET retry_at=now()-interval '46 seconds'")
        self.assertEqual(len(jobs.claim(self.db, lane="pool", pool_slots=32)), 32)

    def test_expired_route_limits_recover_independently_in_the_same_batch(self):
        for uid in range(81, 86):
            self.timeline(handle=f"new{uid}", uid=str(uid), profileRoute="statuses")
        for pid in range(801, 804):
            self.status(str(pid))
        self.db.execute("""INSERT INTO provider_cooldowns VALUES
            ('fxembed_pool:statuses',now()-interval '1 second'),
            ('fxembed_pool:pace:conversation',now()-interval '1 second')""")
        picked = jobs.claim(self.db, lane="pool", pool_slots=12)
        self.assertCountEqual([j["job_type"] for j in picked], ["status", "timeline"])
        self.assertIsNone(self.take())
        self.db.execute("UPDATE jobs SET lease_until=now()-interval '1 second' WHERE state='leased'")
        self.assertEqual(len(jobs.claim(self.db, lane="pool", pool_slots=12)), 2)

    def test_bulk_claim_preserves_independent_unbound_posts_and_scope_exclusion(self):
        for pid in range(201, 210):
            self.status(str(pid), **({"scope": "shared"} if pid < 205 else {}))
        picked = jobs.claim(self.db, lane="pool", pool_slots=4)
        self.assertEqual(len(picked), 4)
        picked += jobs.claim(self.db, lane="pool", pool_slots=6)
        self.assertEqual(len(picked), 6)
        self.assertEqual(len({j["payload"]["scope"] for j in picked}), 6)
        self.assertTrue(all(j["attempts"] == 1 for j in picked))
        self.assertEqual(jobs.claim(self.db, lane="pool", pool_slots=6), [])

    def test_short_worker_wait_does_not_burn_a_retry_or_block_another_source(self):
        self.status()
        job = self.take()
        wait = provider_limit.Waiting(datetime.now(UTC) + timedelta(seconds=3), provider_limit.POOL)
        jobs.return_pool_lease(self.db, job, wait)
        self.assertIsNone(self.take())
        claimed = jobs.claim(self.db, lane="source")
        self.assertEqual(claimed["job_id"], job["job_id"])
        self.assertEqual(claimed["attempts"], 1)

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

    def test_pool_releases_only_the_route_in_cooldown(self):
        self.db.execute("""INSERT INTO provider_cooldowns VALUES
            ('fxembed_pool:conversation',now()+interval '1 minute'),
            ('fxembed_pool:media',now()+interval '2 minutes')""")
        self.status("20")
        self.timeline("still", "10", profileRoute="media")
        self.status("23", capturePolicy={"comments": False})
        self.timeline("open", "12", profileRoute="statuses")
        self.timeline("unknown", None)
        taken = [self.take() for _ in range(3)]
        self.assertCountEqual([t["dedupe_key"] for t in taken], ["open", "unknown", "23"])
        self.assertIsNone(self.take())
        self.db.execute("UPDATE provider_cooldowns SET retry_at=now()-interval '1 sec'")
        self.assertCountEqual([self.take()["dedupe_key"] for _ in range(2)], ["still", "20"])

    def test_pool_conversation_pause_releases_an_issuer_hold_without_moving_its_ticket(self):
        ticket = "p1."+"a"*66
        self.status("20", pool={"next":ticket,"post":"20","ranking":"likes",
                                "holdUntil":int(datetime.now(UTC).timestamp())+70})
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.db.execute("""INSERT INTO provider_cooldowns VALUES
            ('fxembed_pool:pace:conversation', now()+interval '12 seconds')""")
        self.assertIsNone(self.take())
        moved = jobs.claim(self.db, lane="source")
        self.assertEqual(moved["payload"]["pool"]["next"], ticket)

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

    @patch.dict("os.environ", ARCHIVE_POOL_ARTICLES="0")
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

    def test_other_sources_do_not_extend_pool_lookback(self):
        self.timeline(profileRoute="statuses", pool={"listing": True})
        self.db.execute("UPDATE jobs SET state='succeeded', updated_at=now()")
        self.db.execute("""INSERT INTO queue_job_sources
            (job_id,source,requests,failed,limited,saved_pages,added,last_at,last_route,last_ok)
            SELECT job_id,source,1,0,0,1,0,now()-age,'statuses',true
            FROM jobs CROSS JOIN (VALUES ('pool',interval '11 minutes'),
                ('mirror',interval '1 minute'),('official',interval '0 minutes')) AS reads(source,age)""")
        queue(
            self.db,
            "timeline",
            "again",
            {"source": "fxembed", "handle": "reader", "profileRoute": "statuses"},
        )
        job = self.take()
        self.assertIsNotNone(job)
        self.assertEqual(job["dedupe_key"], "again")

    def test_recent_pool_request_still_counts_when_job_timestamp_is_older(self):
        self.status(pool={"status": True})
        self.db.execute(
            "UPDATE jobs SET state='succeeded', updated_at=now()-interval '11 minutes'"
        )
        self.db.execute("""INSERT INTO queue_job_sources
            (job_id,source,requests,failed,limited,saved_pages,added,last_at,last_route,last_ok)
            SELECT job_id,'pool',1,0,0,1,0,now()-interval '9 minutes','status',true FROM jobs""")
        queue(self.db, "status", "again", {"source": "fxembed", "id": "20"})
        self.assertIsNone(self.take())
        self.db.execute(
            "UPDATE queue_job_sources SET last_at=now()-interval '10 minutes'"
        )
        self.assertEqual(self.take()["dedupe_key"], "again")

    def mixed_replies(self):
        self.timeline()
        ingest_page(self.db, {"posts": [
            {"id": str(pid), "text": "post", "author": {"id": "9", "handle": "reader"}}
            for pid in range(20, 25)
        ]})
        self.db.execute("UPDATE jobs SET state='succeeded'")
        for pid in range(20, 25):
            self.status(str(pid), replyQueue=True, userId="9", replyHandle="reader")
        self.db.execute("""UPDATE jobs SET state='succeeded',
                payload=payload||'{"pool":{"status":true,"paged":true,"issue":"pool_mixed"}}'
                WHERE job_type='status' AND dedupe_key < '23'""")
        self.db.execute("""INSERT INTO queue_job_sources(job_id,source,requests,failed,limited,saved_pages,
                         added,last_at,last_route,last_status,last_ok)
                         SELECT job_id,'pool',1,1,0,0,0,now()-interval '10 seconds','conversation',200,false
                         FROM jobs WHERE state='succeeded' AND job_type='status'""")

    def test_automatic_mixed_replies_yield_only_one_authors_fresh_conversations(self):
        self.mixed_replies()
        self.status("60")
        # An independent subject remains eligible, with no extra cooldown row,
        # no job mutation and no impact on the anonymous reader.
        tasks = jobs.claim(self.db, lane="pool", pool_slots=6)
        self.assertEqual([job["payload"]["id"] for job in tasks], ["60"])
        self.assertIsNone(self.take())
        self.assertFalse(self.db.execute("SELECT FROM provider_cooldowns").fetchall())
        task = jobs.claim(self.db, lane="source")
        self.assertEqual(task["payload"]["id"], "23")
        self.assertEqual(task["attempts"], 1)

    def test_mixed_response_window_requires_distinct_matching_owner_and_recovers(self):
        self.mixed_replies()
        for tweak in (
            "UPDATE jobs SET payload=jsonb_set(payload,'{userId}','\"3\"') WHERE dedupe_key='21'",
            "UPDATE jobs SET payload=jsonb_set(payload,'{id}','\"22\"') WHERE dedupe_key='21'",
            "UPDATE jobs SET payload=payload-'replyQueue' WHERE dedupe_key='21'",
            "UPDATE jobs SET payload=payload||'{\"forceNext\":\"single\"}' WHERE state='ready'",
            "UPDATE queue_job_sources SET last_route='replies'",
            "UPDATE queue_job_sources SET last_ok=true,last_at=now(),failed=0 WHERE job_id=(SELECT min(job_id) FROM queue_job_sources)",
            "UPDATE queue_job_sources SET last_at=now()-interval '11 minutes'",
            "UPDATE queue_job_sources SET last_at=now()-interval '2 minutes'",
            "UPDATE queue_job_sources SET last_status=429",
            "INSERT INTO provider_cooldowns VALUES ('fxembed',now()+interval '3 minutes'),('fxembed_mirror',now()+interval '1 minute')",
        ):
            with self.subTest(tweak=tweak), self.db.transaction(force_rollback=True):
                self.db.execute(tweak)
                self.assertIsNotNone(self.take())
        # After the observation window only one real probe may be in flight.
        self.db.execute("UPDATE queue_job_sources SET last_at=now()-interval '2 minutes'")
        self.assertIsNotNone(self.take())
        self.assertIsNone(self.take())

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

    def test_pool_continuation_ignores_a_recent_head_and_preserves_anonymous_progress(
        self,
    ):
        saved = {
            "next": "p1." + "a" * 48,
            "route": "replies",
            "uid": "9",
            "paged": True,
        }
        self.timeline(pool=saved)
        queue(
            self.db,
            "timeline",
            "sibling",
            {"source": "fxembed", "handle": "reader", "pool": {"listing": True}},
        )
        self.db.execute("""INSERT INTO source_progress(scope,cursor,state,pages)
            VALUES ('reader:fxembed','official','in_progress',3)""")
        job = self.take()
        self.assertEqual(job["payload"]["pool"], saved)
        self.assertEqual(job["attempts"], 0)
        self.assertEqual(
            self.db.execute("SELECT cursor FROM source_progress").fetchone()["cursor"],
            "official",
        )

    def test_pool_ticket_cannot_cross_an_owner_tab_or_task(self):
        saved = {"next": "p1." + "a" * 48, "route": "media", "uid": "9", "paged": True}
        self.timeline(profileRoute="media")
        self.status(pool=saved)
        for override in (
            {"uid": "12"},
            {"uid": 9},
            {"route": "statuses"},
            {"listing": True},
            {"next": "official"},
            {"next": "p1." + "a" * 47},
            {"next": "p1." + "x" * 6001},
            {"next": "p1." + "*" * 60},
            {"next": None},
            {"next": 42},
        ):
            self.db.execute(
                """UPDATE jobs SET payload=payload||%s WHERE job_type='timeline'""",
                (Jsonb({"pool": {**saved, **override}}),),
            )
            self.assertIsNone(self.take(), override)

    def test_only_a_recent_legacy_success_is_probed_once_after_anonymous_5xx(self):
        self.timeline(pool={"listing": True, "added": 0})
        self.db.execute("""INSERT INTO source_progress(scope,cursor,state,pages)
            VALUES ('reader:fxembed','official','in_progress',3)""")
        self.assertIsNone(self.take())
        self.db.execute(
            "UPDATE jobs SET last_error_code='http_500',updated_at=now()-interval '16 minutes'"
        )
        self.assertIsNone(self.take())
        self.db.execute(
            "UPDATE jobs SET updated_at=now(),payload=payload #- '{pool,added}'"
        )
        self.assertIsNone(self.take())
        self.db.execute(
            """UPDATE jobs SET payload=jsonb_set(payload,'{pool,added}','0')"""
        )
        job = self.take()
        self.assertIsNotNone(job)
        jobs.release(self.db, job, "ready", error="http_500")
        self.db.execute(
            """UPDATE jobs SET payload=jsonb_set(payload,'{pool,paged}','true')"""
        )
        self.assertIsNone(self.take())

    def test_fresh_head_gets_a_short_lead_but_does_not_starve_an_older_page(self):
        saved = {
            "next": "p1." + "z" * 6000,
            "route": "statuses",
            "uid": "9",
            "paged": True,
        }
        self.timeline(profileRoute="statuses", pool=saved)
        self.timeline("fresh", "10")
        self.assertEqual(self.take()["dedupe_key"], "fresh")
        self.db.execute(
            "UPDATE jobs SET updated_at=now()-interval '2 minutes' WHERE dedupe_key='reader'"
        )
        self.timeline("later", "11")
        self.assertEqual(self.take()["dedupe_key"], "reader")

    def test_short_soft_pacing_does_not_replay_a_healthy_public_walk(self):
        from time import time

        saved = jobs.pool_transfer.advance({}, "9", "replies", [{"id": "120"}], "p1."+"k"*48, 1, 25)
        jobs.pool_transfer.defer_page(saved, time()+2)
        self.timeline(pool=saved)
        self.db.execute("""INSERT INTO provider_cooldowns VALUES
                          ('fxembed_pool:pace:replies',now()+interval '1.1 seconds')""")
        self.assertIsNone(self.take())
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        # A real outage, however short, still makes room for a healthy source.
        self.db.execute("""INSERT INTO provider_cooldowns VALUES
                          ('fxembed_pool:replies',now()+interval '1 second')""")
        self.assertEqual(jobs.claim(self.db, lane="source")["dedupe_key"], "reader")

    def test_quantum_rotates_without_making_a_healthy_ticket_ineligible(self):
        checkpoint = jobs.pool_transfer.advance(
            {"pages": 24}, "9", "replies", [{"id": "100"}], "p1." + "q" * 48, 1, 25
        )
        self.timeline(pool=checkpoint)
        self.timeline("quiet", "10")
        self.assertEqual(self.take()["dedupe_key"], "quiet")
        self.assertIsNone(jobs.claim(self.db, lane="source"))  # no speculative restart
        self.assertEqual(self.take()["payload"]["pool"]["next"], checkpoint["next"])

    def test_quantum_does_not_replace_a_real_issuer_deadline(self):
        from time import time

        checkpoint = jobs.pool_transfer.advance(
            {"pages": 24}, "9", "replies", [{"id": "100"}], "p1." + "q" * 48, 1, 25
        )
        deadline = time() + 12
        jobs.pool_transfer.defer_page(checkpoint, deadline)
        self.assertEqual(checkpoint["retryAt"], deadline)
        self.timeline(pool=checkpoint)
        self.assertIsNone(self.take())
        self.assertEqual(jobs.claim(self.db, lane="source")["dedupe_key"], "reader")

    def test_live_pool_lease_keeps_its_turn_before_a_fresh_head(self):
        until = self.db.execute(
            "SELECT extract(epoch FROM now())::float8 + 300 AS deadline"
        ).fetchone()["deadline"]
        self.timeline("first", "8")
        self.timeline(
            pool={
                "next": "p1." + "a" * 48,
                "route": "replies",
                "uid": "9",
                "paged": True,
                "holdUntil": until,
            }
        )
        self.assertEqual(self.take()["dedupe_key"], "reader")
        self.assertEqual(self.take()["dedupe_key"], "first")

    def test_unleased_page_precedes_new_local_cooldown_and_keeps_provider_hold(self):
        self.timeline("delayed", "8")
        self.db.execute(
            "UPDATE jobs SET last_error_code='route_cooling',run_after=now()+interval '10 minutes'"
        )
        self.timeline(
            pool={
                "next": "p1." + "b" * 48,
                "route": "replies",
                "uid": "9",
                "paged": True,
                "holdUntil": "invalid",
            }
        )
        self.assertEqual(self.take()["dedupe_key"], "reader")
        self.db.execute(
            "INSERT INTO provider_cooldowns VALUES ('fxembed_mirror',now()+interval '1 hour')"
        )
        self.db.execute(
            "INSERT INTO public_target_holds VALUES ('fxembed_mirror','uid:8',now()+interval '1 hour')"
        )
        self.assertIsNone(self.take())
        self.db.execute("DELETE FROM public_target_holds")
        self.assertEqual(self.take()["dedupe_key"], "delayed")

    def test_retry_deadline_defers_only_the_pool_continuation(self):
        until = self.db.execute(
            "SELECT extract(epoch FROM now())::float8 + 120 AS deadline"
        ).fetchone()["deadline"]
        self.timeline(
            pool={
                "next": "p1." + "a" * 48,
                "route": "replies",
                "uid": "9",
                "paged": True,
                "retryAt": until,
            }
        )
        self.assertIsNone(self.take())
        other = jobs.claim(self.db, lane="source")
        self.assertEqual(other["payload"]["handle"], "reader")
        jobs.release(self.db, other, "ready", error="http_500")
        self.assertIsNone(self.take())
        self.db.execute("""UPDATE jobs SET payload=jsonb_set(payload,'{pool,retryAt}',
                         to_jsonb(extract(epoch FROM now())-1))""")
        self.assertEqual(self.take()["payload"]["handle"], "reader")
