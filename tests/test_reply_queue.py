"""Anonymous, bounded comment refresh uses only verified target timelines."""

from unittest import TestCase
from unittest.mock import patch

from worker import crawl, jobs, public_recovery, reply_queue
from worker.database import connect
from worker.ingest import exclude
from worker.media import UpstreamError
from worker.private_targets import list_targets
from worker.remote_state import mark_protected
from worker.sources import SourceError


def row(pid="10", count=1, author="9", **extra):
    return {
        "id": pid,
        "text": f"post {pid}",
        "author": {
            "id": author,
            "screen_name": "reader" if author == "9" else "other",
            "protected": False,
        },
        "replies": count,
        **extra,
    }


class ReplyQueueTest(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.http = self.enterContext(patch("worker.sources.request_json"))
        crawl.enqueue(self.db, [("handle", "reader")])

    def publish(self, *rows):
        self.db.execute("UPDATE targets SET next_sync=now() WHERE handle='reader'")
        jobs.schedule(self.db)
        task = jobs.claim(self.db, lane="source")
        self.assertEqual(task["job_type"], "timeline")
        if not task["payload"].get("anchorUserId"):
            self.http.side_effect = [{"user": row()["author"]}, {"results": list(rows)}]
        else:
            self.http.side_effect = [{"results": list(rows)}]
        jobs.process(self.db, task)
        self.http.side_effect = None
        self.http.reset_mock()
        jobs.schedule(self.db)
        return task["job_id"]

    def children(self):
        return self.db.execute(
            "SELECT * FROM jobs WHERE job_type='status' AND payload ? 'replyQueue' ORDER BY job_id"
        ).fetchall()

    def test_dispatch_does_not_recheck_the_whole_backlog_to_pick_one(self):
        from worker.ingest import ingest_page
        self.db.execute("UPDATE targets SET user_id='9' WHERE handle='reader'")
        ingest_page(self.db, {"posts": [{"id": str(i), "author": {"id": "9"}}
                                       for i in range(2000, 2500)]})
        parent = self.db.execute("""INSERT INTO jobs(job_type,dedupe_key,payload)
            VALUES ('timeline','seed','{}') RETURNING job_id""").fetchone()["job_id"]
        self.db.execute("""INSERT INTO reply_candidates(post_id,author_uid,handle,parent_job_id,reported)
            SELECT post_id,'9','reader',%s,2 FROM posts ORDER BY post_id""", (parent,))
        self.db.execute("ANALYZE reply_candidates")
        # Count eligibility checks without relying on machine timings.
        self.db.execute("CREATE TEMP SEQUENCE checked")
        self.db.execute("""CREATE TEMP VIEW public_reply_targets AS
            SELECT * FROM xarchive.public_reply_targets WHERE nextval('checked')>2""")
        reply_queue.dispatch(self.db)
        self.assertEqual(len(self.children()), 1)
        self.assertLess(self.db.execute("SELECT last_value FROM checked").fetchone()["last_value"], 20)

    def lease(self):
        job = jobs.claim(self.db, lane="source")
        self.assertIsNotNone(job)
        self.assertEqual(job["job_type"], "status")
        return job

    def _wave(self):
        self.publish(row("11"), row("12"), row("13"))
        for _ in range(3):
            reply_queue.dispatch(self.db)
        self.assertEqual(len(self.children()), 3)

    def test_two_distinct_verified_conversations_can_share_idle_readers_only(self):
        self._wave()
        first = self.lease()
        with patch("worker.pool_client.enabled", return_value=True):
            second = jobs.claim(self.db, lane="pool")
            self.assertIsNotNone(second)
            self.assertNotEqual(first["payload"]["id"], second["payload"]["id"])
            self.assertIsNone(jobs.claim(self.db, lane="source"))
            self.assertIsNone(jobs.claim(self.db, lane="pool"))
        jobs.release(self.db, first, "succeeded")
        third = self.lease()
        self.assertEqual(len({x["payload"]["id"] for x in (first, second, third)}), 3)

    def test_overlap_is_denied_for_nonpublic_or_nonindependent_jobs(self):
        self._wave()
        first = self.lease()
        for condition in ("replyRechecks", "mark", "replyCheck", "sourceRefused", "privateUid",
                          "manual", "same_id", "same_scope", "missing_target", "inactive", "expired_policy"):
            with self.subTest(condition=condition), self.db.transaction(force_rollback=True):
                if condition == "inactive":
                    self.db.execute("UPDATE targets SET state='disabled'")
                elif condition == "expired_policy":
                    self.db.execute("""UPDATE targets SET capture_policy='{"comments":false}'""")
                elif condition == "manual":
                    self.db.execute("UPDATE jobs SET payload=payload-'replyQueue' WHERE job_id=%s",
                                    (first["job_id"],))
                elif condition == "missing_target":
                    self.db.execute("UPDATE jobs SET payload=payload||jsonb_build_object('id','100001') WHERE state='ready'")
                elif condition in ("same_id", "same_scope"):
                    key = condition.split("_")[1]
                    self.db.execute("""UPDATE jobs SET payload=payload||jsonb_build_object(%s::text,%s::text)
                                       WHERE state='ready'""", (key, first["payload"][key]))
                else:
                    self.db.execute("""UPDATE jobs SET payload=payload||jsonb_build_object(%s::text,true)
                                       WHERE state='ready'""", (condition,))
                self.assertIsNone(jobs.claim(self.db, lane="source"))

    def test_new_foreground_task_drains_borrowed_capacity_without_starving(self):
        self._wave()
        first, second = self.lease(), self.lease()
        self.db.execute("""INSERT INTO jobs(job_type,dedupe_key,priority,payload)
                           VALUES ('timeline','human',%s,'{"source":"fxembed","handle":"reader","userId":"9"}')""",
                        (jobs.FIRST_CAPTURE,))
        jobs.release(self.db, first, "succeeded")
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        jobs.release(self.db, second, "succeeded")
        self.assertEqual(jobs.claim(self.db, lane="source")["dedupe_key"], "human")

    def test_dispatch_diversifies_authors_before_queueing_more_serial_work(self):
        from worker.ingest import ingest_page

        self.db.execute("UPDATE targets SET user_id='9' WHERE handle='reader'")
        self.db.execute("INSERT INTO targets(handle,user_id,source) VALUES ('other','8','fxembed')")
        ingest_page(self.db, {"posts": [
            {"id": str(i), "author": {"id": "8" if i == 200 else "9"}} for i in (100, 101, 102, 200)
        ]})
        parent = self.db.execute("""INSERT INTO jobs(job_type,dedupe_key,payload)
            VALUES ('timeline','dispatch','{}') RETURNING job_id""").fetchone()["job_id"]
        self.db.execute("""INSERT INTO reply_candidates(post_id,author_uid,handle,parent_job_id,reported,observed_at)
            SELECT post_id,author_user_id,CASE WHEN author_user_id='9' THEN 'reader' ELSE 'other' END,
                   %s,2,now() FROM posts""", (parent,))
        with patch.object(reply_queue, "limit", return_value=3):
            for _ in range(5):
                reply_queue.dispatch(self.db)
        self.assertEqual([j["payload"]["id"] for j in self.children()], ["100", "200", "101"])

    def test_only_target_posts_with_positive_counts_can_schedule(self):
        exclude(self.db, "18")
        parent = self.publish(
            row(quote=row("11")),
            row("12", 0),
            row("13", None),
            row("14", author="3"),
            row("15", recommended=True),
            row("16", reposted_by=row()["author"]),
            row("17", True),
            row("18"),
            row("19", -2),
        )
        children = self.children()
        self.assertEqual([j["payload"]["id"] for j in children], ["10"])
        self.assertEqual(children[0]["parent_job_id"], parent)
        self.assertTrue(any(j.get("replyQueue") for j in crawl.dashboard(self.db, {})["jobs"]))

    def test_conversation_uses_shared_paging_with_no_recursive_queue(self):
        self.publish(row(count=2))
        self.http.return_value = {
            "status": row(count=2),
            "replies": [
                row("12", author="8", replying_to={"status": "10"}),
                row("13", author="7", replying_to={"status": "444"}),
            ],
            "cursor": {"bottom": "tail"},
        }
        jobs.process(self.db, self.lease())
        self.assertTrue(self.http.call_args.args[0].endswith("/2/conversation/10"))
        self.db.execute("UPDATE jobs SET run_after=now() WHERE job_type='status'")
        self.http.return_value = {
            "status": row(count=2),
            "replies": [row("14", author="6", replying_to={"status": "10"})],
        }
        jobs.process(self.db, self.lease())
        self.assertEqual(self.http.call_args.args[1]["cursor"], "tail")
        self.assertEqual(self.children()[0]["state"], "succeeded")
        self.assertEqual(
            [
                p["source_post_id"]
                for p in self.db.execute(
                    "SELECT source_post_id FROM post_relations WHERE target_post_id='10' ORDER BY 1"
                )
            ],
            ["12", "14"],
        )
        self.assertFalse(self.db.execute("SELECT FROM posts WHERE post_id='13'").fetchone())
        self.assertEqual(self.db.execute("SELECT count(*) AS n FROM targets").fetchone()["n"], 1)
        jobs.schedule(self.db)
        self.assertEqual(len(self.children()), 1)

    def test_active_limit_priority_and_global_cooldown(self):
        self.publish(*(row(str(i)) for i in range(100, 125)))
        for _ in range(25):
            jobs.schedule(self.db)
        self.assertLess(len(self.children()), 25)
        self.assertTrue(self.children())
        crawl.enqueue(self.db, [("status", "88")])
        self.db.execute(
            "INSERT INTO provider_cooldowns VALUES ('fxembed',now()+interval '5 minutes')"
        )
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.db.execute("DELETE FROM provider_cooldowns")
        self.assertEqual(self.lease()["payload"]["id"], "88")

    def test_healthy_mirror_admits_independent_comment_hints_while_official_is_cooling(self):
        self.publish(row("10"), row("11"))
        self.assertEqual(len(self.children()), 1)
        self.enterContext(patch.dict("os.environ", {"FXEMBED_SECONDARY_ORIGIN": "https://mirror.example.org"}))
        self.db.execute("""INSERT INTO provider_cooldowns VALUES
                          ('fxembed',now()+interval '1 hour'),('fxembed_mirror',now()+interval '1 hour')""")
        jobs.schedule(self.db)
        self.assertEqual(len(self.children()), 1)
        self.db.execute("DELETE FROM provider_cooldowns WHERE provider='fxembed_mirror'")
        jobs.schedule(self.db)
        self.assertEqual(len(self.children()), 2)
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.assertTrue(jobs.claim(self.db, lane="mirror")["payload"]["replyQueue"])

    def test_repeated_page_does_not_repeat_lookup_but_larger_count_can_refresh(self):
        self.publish(row())
        self.http.return_value = {
            "status": row(),
            "replies": [row("12", author="8", replying_to={"status": "10"})],
        }
        jobs.process(self.db, self.lease())
        self.db.execute("UPDATE jobs SET run_after=now() WHERE job_type='timeline'")
        self.publish(row())
        self.assertEqual(len(self.children()), 1)
        self.db.execute("UPDATE jobs SET run_after=now() WHERE job_type='timeline'")
        self.publish(row(count=3))
        self.assertEqual(len(self.children()), 2)

    def test_target_stop_revokes_inflight_and_individual_pause_survives_sync(self):
        self.publish(row(), row("20"))
        jobs.schedule(self.db)
        self.assertEqual(len(self.children()), 2)
        first, second = self.children()
        self.assertTrue(crawl.pause_job(self.db, first["job_id"]))
        self.assertEqual(self.lease()["job_id"], second["job_id"])
        self.assertTrue(crawl.control_target(self.db, "reader", "pause"))
        self.assertEqual([r["state"] for r in self.children()], ["paused", "paused"])
        self.assertTrue(crawl.control_target(self.db, "reader", "resume"))
        self.assertEqual(self.children()[0]["state"], "paused")

    def test_parent_recovery_resumes_only_the_same_public_reply_checkpoint(self):
        self.publish(row())
        job = self.lease()
        self.db.execute("UPDATE targets SET state='paused' WHERE handle='reader'")
        jobs.process(self.db, job)
        self.assertEqual(self.children()[0]["last_error_code"], "reply_scope_changed")
        self.http.assert_not_called()
        jobs.schedule(self.db)
        self.assertEqual(self.children()[0]["state"], "paused")
        self.db.execute("UPDATE targets SET state='syncing' WHERE handle='reader'")
        with patch.dict("os.environ", {"ARCHIVE_REPLY_QUEUE_LIMIT": "0"}):
            jobs.schedule(self.db)
        self.assertEqual(self.children()[0]["state"], "paused")
        jobs.schedule(self.db)
        jobs.schedule(self.db)
        self.assertEqual(len(self.children()), 1)
        resumed = self.lease()
        self.assertEqual(resumed["job_id"], job["job_id"])
        self.assertEqual(resumed["payload"]["scope"], job["payload"]["scope"])
        self.assertIsNone(resumed["last_error_code"])

    def test_fresh_beats_aged_replies_which_still_beat_regular_syncs(self):
        self.publish(row())
        self.db.execute("UPDATE jobs SET run_after=now()-interval '6 minutes' WHERE job_type='status'")
        crawl.enqueue(self.db, [("handle", "fresh")])
        with self.db.pipeline():
            jobs.schedule(self.db)
        self.assertEqual(jobs.claim(self.db, lane="source")["payload"]["handle"], "fresh")
        self.db.execute("""INSERT INTO jobs(job_type,dedupe_key,payload)
            VALUES ('timeline','regular','{"source":"fxembed","handle":"regular"}')""")
        self.assertEqual(self.lease()["payload"]["id"], "10")

    def test_moved_owner_and_unavailable_post_cannot_resume_automatically(self):
        self.publish(row())
        self.db.execute("UPDATE jobs SET state='paused',last_error_code='reply_scope_changed' WHERE job_type='status'")
        self.db.execute("UPDATE targets SET user_id='88' WHERE handle='reader'")
        jobs.schedule(self.db)
        self.assertEqual(self.children()[0]["state"], "paused")
        self.db.execute("UPDATE targets SET user_id='9' WHERE handle='reader'")
        self.db.execute("UPDATE posts SET availability='unavailable' WHERE post_id='10'")
        jobs.schedule(self.db)
        self.assertEqual(self.children()[0]["state"], "paused")

    def test_missing_remote_replies_close_only_the_automatic_task_and_keep_public_refresh(self):
        self.publish(row(count=3))
        job = self.lease()
        self.db.execute("INSERT INTO remote_posts(post_id,reason) VALUES ('10','unavailable')")
        jobs.process(self.db, job)
        self.http.assert_not_called()
        result = self.children()[0]
        self.assertEqual(result["state"], "succeeded")
        self.assertEqual(result["payload"]["replyClosedReason"], "remote_unavailable")
        self.assertIsNone(result["last_error_code"])
        progress = self.db.execute("SELECT * FROM source_progress WHERE mode='status'").fetchone()
        self.assertEqual((progress["reply_state"], progress["reported_replies"]), ("visible_only", 3))
        self.assertEqual((progress["pages"], progress["endpoint"]), (0, None))
        self.assertTrue(self.db.execute("SELECT FROM remote_posts WHERE resolved_at IS NULL").fetchall())
        self.assertEqual(public_recovery.finish_unavailable_replies(self.db), 0)
        self.db.execute("UPDATE jobs SET run_after=now() WHERE job_type='timeline'")
        self.publish(row(count=5))
        self.assertEqual(len(self.children()), 1)
        self.assertEqual(crawl.enqueue(self.db, [("status", "10")], refresh=True)["queued"], 1)

    def test_unavailable_reply_cleanup_preserves_unsafe_scopes_and_unfinished_pages(self):
        self.publish(*(row(str(i)) for i in range(10, 16)))
        for _ in range(5):
            jobs.schedule(self.db)
        self.db.execute("""UPDATE jobs SET state='paused',last_error_code='reply_scope_changed'
                           WHERE job_type='status'""")
        self.db.execute("""INSERT INTO remote_posts(post_id,reason)
                           SELECT post_id,CASE WHEN post_id='11' THEN 'restricted' ELSE 'unavailable' END
                           FROM posts""")
        self.db.execute("UPDATE jobs SET last_error_code='manual_pause' WHERE payload->>'id'='12'")
        self.db.execute("""INSERT INTO source_progress(scope,provider,target,mode,state,reply_state)
                           SELECT (payload->>'scope')||':fxembed','fxembed','10','status','http_404','unavailable'
                           FROM jobs WHERE payload->>'id'='10'""")
        self.db.execute("""INSERT INTO source_progress(scope,provider,target,mode,state,cursor,pages)
                           SELECT (payload->>'scope')||':fxembed','fxembed','13','status','in_progress','cursor',1
                           FROM jobs WHERE payload->>'id'='13'""")
        self.db.execute("UPDATE jobs SET payload=payload-'replyQueue' WHERE payload->>'id'='14'")
        exclude(self.db, "15")
        self.assertEqual(public_recovery.finish_unavailable_replies(self.db), 1)
        closed = self.db.execute(
            """SELECT payload->>'id' AS id,payload->>'replySourceState' AS source_state
               FROM jobs WHERE job_type='status' AND state='succeeded'"""
        ).fetchall()
        self.assertEqual(closed, [{"id": "10", "source_state": "http_404"}])
        self.assertEqual(self.db.execute("SELECT cursor FROM source_progress WHERE target='13'").fetchone()["cursor"],
                         "cursor")

    def test_private_evidence_before_dispatch_or_after_lease_blocks_request(self):
        self.publish(row(), row("20"))
        job = self.lease()
        mark_protected(self.db, "9", "reader")
        jobs.process(self.db, job)
        self.http.assert_not_called()
        self.assertEqual(self.children()[0]["state"], "paused")
        jobs.schedule(self.db)
        self.assertEqual(len(self.children()), 1)

    def test_gateway_error_with_an_explicit_denial_does_not_fan_out(self):
        self.publish(row())
        self.http.return_value = {"code": 503, "reason": "protected"}
        job = self.lease()
        with self.assertRaises((UpstreamError, SourceError)) as error:
            jobs.process(self.db, job)
        jobs.handle_failure(self.db, job, error.exception)
        self.assertEqual(self.http.call_count, 1)
        self.assertEqual(self.children()[0]["state"], "succeeded")
        self.assertEqual(self.children()[0]["payload"]["retiredReason"], "remote_post")
        self.assertFalse(list_targets(self.db))

    def test_protected_owner_stops_historical_and_manual_retries(self):
        self.publish(row())
        child = self.children()[0]
        mark_protected(self.db, "9", "reader")
        self.db.execute("""UPDATE jobs SET state='dead_letter',attempts=5,max_attempts=5,
                           last_error_code='missing_replies' WHERE job_type='status'""")
        jobs.schedule(self.db)
        self.assertEqual(self.children()[0]["state"], "dead_letter")
        self.assertFalse(crawl.retry_job(self.db, child["job_id"]))
        self.http.assert_not_called()

    def test_owner_lock_during_failure_prevents_a_public_handoff(self):
        self.publish(row())
        job = self.lease()
        mark_protected(self.db, "9", "reader")
        jobs.handle_failure(self.db, job, UpstreamError(503))
        jobs.schedule(self.db)
        child = self.children()[0]
        self.assertEqual((child["state"], child["last_error_code"]), ("paused", "reply_scope_changed"))
        self.assertNotIn("publicHandoff", child["payload"])

    def test_prior_protected_evidence_prevents_dispatch_and_public_repair(self):
        self.publish(row(), row("20"))
        self.db.execute("""UPDATE source_records SET body=jsonb_set(body,'{author,protected}','true')
                           WHERE post_id IN ('10','20')""")
        self.http.return_value = {"status": row(), "replies": []}
        jobs.process(self.db, self.lease())
        self.http.assert_not_called()
        jobs.schedule(self.db)
        self.assertEqual([c["state"] for c in self.children()], ["paused"])

    def test_protected_focal_author_on_later_page_stops_without_losing_cursor(self):
        self.publish(row(count=2))
        self.http.return_value = {
            "status": row(count=2),
            "replies": [row("12", author="8", replying_to={"status": "10"})],
            "cursor": {"bottom": "next"},
        }
        jobs.process(self.db, self.lease())
        self.db.execute("UPDATE jobs SET run_after=now() WHERE job_type='status'")
        self.http.return_value = {"status": {**row(), "author": {**row()["author"], "protected": True}}}
        job = self.lease()
        with self.assertRaises(SourceError) as error:
            jobs.process(self.db, job)
        jobs.handle_failure(self.db, job, error.exception)
        jobs.schedule(self.db)
        self.assertEqual(self.children()[0]["state"], "paused")
        self.assertEqual(self.http.call_count, 2)
        self.assertEqual(self.db.execute(
            "SELECT cursor FROM source_progress WHERE mode='status'"
        ).fetchone()["cursor"], "next")
        self.assertFalse(list_targets(self.db))

    def test_status_does_not_trigger_personal_or_paid_fallback(self):
        self.publish(row())
        job = self.lease()
        with patch.dict(
            "os.environ", {"TWITTERAPI_IO_KEY": "dummy", "ARCHIVE_ENABLE_PAID_FALLBACK": "1"}
        ):
            jobs.handle_failure(self.db, {**job, "attempts": 2}, UpstreamError(500))
        self.assertEqual(self.children()[0]["payload"]["source"], "fxembed")
        self.db.execute("UPDATE jobs SET run_after=now() WHERE job_type='status'")
        jobs.handle_failure(self.db, self.lease(), SourceError("restricted", "post_protected"))
        self.assertEqual(list_targets(self.db), [])
        self.assertEqual(crawl.enqueue(self.db, [("status", "10")])["queued"], 0)

    def test_manual_paused_or_queued_job_is_not_replaced_by_automatic_work(self):
        self.publish(row(count=0))
        crawl.enqueue(self.db, [("status", "10")])
        manual = self.db.execute("SELECT * FROM jobs WHERE job_type='status'").fetchone()
        self.assertTrue(crawl.pause_job(self.db, manual["job_id"]))
        self.db.execute("UPDATE jobs SET run_after=now() WHERE job_type='timeline'")
        self.publish(row())
        self.assertFalse(self.children())

    def test_reply_target_is_read_again_under_the_lease_after_io(self):
        self.publish(row())
        job = self.lease()

        def delayed(*args, **kwargs):
            self.db.execute("""UPDATE targets SET capture_policy=capture_policy||'{"comments":false}'::jsonb
                               WHERE handle='reader'""")
            return {
                "status": row(),
                "replies": [row("11", author="8", replying_to={"status": "10"})],
            }

        self.http.side_effect = delayed
        with patch.object(reply_queue, "target_read", wraps=reply_queue.target_read) as checks:
            jobs.process(self.db, job)
        self.assertEqual(checks.call_count, 2)
        self.assertFalse(self.db.execute("SELECT FROM posts WHERE post_id='11'").fetchone())
        self.assertEqual(self.children()[0]["state"], "paused")

    def test_response_received_after_owner_lock_is_discarded(self):
        self.publish(row())

        def delayed(*args, **kwargs):
            mark_protected(self.db, "9", "reader")
            return {
                "status": row(),
                "replies": [row("11", author="8", replying_to={"status": "10"})],
            }

        self.http.side_effect = delayed
        jobs.process(self.db, self.lease())
        self.assertFalse(self.db.execute("SELECT FROM posts WHERE post_id='11'").fetchone())
        self.assertEqual(self.children()[0]["state"], "paused")

    def test_missing_comment_list_ends_the_job_without_another_ranking(self):
        self.publish(row(count=1))
        self.http.return_value = {"status": row(count=1)}
        jobs.process(self.db, self.lease())
        self.assertNotIn("ranking", self.children()[0]["payload"])
        self.assertEqual(self.children()[0]["state"], "succeeded")
        self.assertEqual(self.http.call_count, 1)
        self.assertEqual(self.db.execute(
            "SELECT reply_state FROM source_progress WHERE mode='status'"
        ).fetchone()["reply_state"], "visible_only")

    def _next_page(self):
        self.db.execute("UPDATE jobs SET run_after=now() WHERE job_type='status'")
        return self.lease()

    def _tail(self):
        self.publish(row(count=3))
        self.http.return_value = {
            "status": row(count=3), "cursor": {"bottom": "tail"},
            "replies": [row("12", author="8", replying_to={"status": "10"})],
        }
        jobs.process(self.db, self.lease())
        self.http.reset_mock()

    def _miss(self, exc):
        job = self._next_page()
        self.http.side_effect = exc
        with self.assertRaises(type(exc)) as err:
            jobs.process(self.db, job)
        jobs.handle_failure(self.db, job, err.exception)
        self.http.side_effect = None

    def test_missing_replies_stop_at_second_failure_preserving_history(self):
        self._tail()
        for state in ("ready", "succeeded"):
            self._miss(SourceError("missing", "missing_replies", retryable=True))
            self.assertEqual(self.children()[0]["state"], state)
        self.assertEqual(self.http.call_count, 2)
        progress = self.db.execute("SELECT * FROM source_progress WHERE mode='status'").fetchone()
        self.assertEqual(progress["reply_state"], "visible_only")
        self.assertEqual(progress["reply_ids"], ["12"])
        self.assertFalse(self.db.execute("SELECT FROM remote_posts").fetchone())
        self.assertFalse(crawl.dashboard(self.db, {"filter": "partial"})["jobs"])
        for _ in range(3):
            jobs.schedule(self.db)
        self.assertIsNone(jobs.claim(self.db, lane="source"))

    def test_cursor_miss_checks_focal_post_without_transfer_and_can_close(self):
        self._tail()
        self._miss(UpstreamError(404))
        self.assertFalse(self.db.execute("SELECT FROM remote_posts").fetchone())
        self.assertEqual(self.children()[0]["state"], "ready")
        self._miss(UpstreamError(404))
        self.assertEqual(len(self.http.call_args_list), 2)
        self.assertTrue(self.http.call_args.args[0].endswith("/2/status/10"))
        self.assertFalse(self.http.call_args.args[1].get("cursor"))
        self.assertEqual(self.children()[0]["state"], "succeeded")
        self.assertEqual(self.db.execute("SELECT reason FROM remote_posts").fetchone()["reason"], "unavailable")
        self.assertEqual(self.db.execute("SELECT count(*) AS n FROM posts WHERE NOT is_stub").fetchone()["n"], 2)

    def test_legacy_paused_404_with_pool_page_checks_once_without_restarting(self):
        self._tail()
        self.db.execute("""UPDATE jobs SET state='paused',last_error_code='http_404',attempts=1,
                         payload=payload||'{"pool":{"status":true}}',run_after=now()
                         WHERE job_type='status'""")
        self.db.execute("UPDATE source_progress SET state='http_404',cursor=NULL WHERE mode='status'")
        jobs.schedule(self.db)
        self.http.return_value = {"status": row(count=3)}
        jobs.process(self.db, self._next_page())
        self.assertTrue(self.http.call_args.args[0].endswith("/2/status/10"))
        self.assertEqual(self.http.call_count, 1)
        self.assertEqual(self.children()[0]["state"], "succeeded")
        self.assertFalse(self.db.execute("SELECT FROM remote_posts").fetchone())
        self.assertEqual(self.db.execute("SELECT reply_state FROM source_progress WHERE mode='status'").fetchone()["reply_state"], "visible_only")

    def test_transient_failure_during_verification_never_proves_disappearance(self):
        self._tail()
        self._miss(UpstreamError(404))
        self._miss(UpstreamError(503, 30))
        self.assertEqual(self.children()[0]["state"], "ready")
        self.assertFalse(self.db.execute("SELECT FROM remote_posts").fetchone())
        self.assertEqual(self.db.execute("SELECT cursor FROM source_progress WHERE mode='status'").fetchone()["cursor"], "tail")

    def test_empty_conversation_with_positive_count_has_one_bounded_recheck(self):
        self.publish(row(count=3))
        self.http.return_value = {"status": row(count=3), "replies": []}
        jobs.process(self.db, self.lease())
        self.assertEqual(self.children()[0]["state"], "ready")
        jobs.process(self.db, self._next_page())
        for _ in range(3):
            jobs.schedule(self.db)
        self.assertEqual(self.http.call_count, 2)
        self.assertEqual(self.children()[0]["state"], "succeeded")
        self.assertFalse(self.db.execute("SELECT FROM remote_posts").fetchone())

    def test_unusable_first_response_then_missing_does_not_label_the_root(self):
        self.publish(row())
        job = self.lease()
        self.http.side_effect = [{"code": 204}, UpstreamError(404)]
        with self.assertRaises(UpstreamError) as err:
            jobs.process(self.db, job)
        jobs.handle_failure(self.db, job, err.exception)
        self.assertEqual(self.http.call_count, 2)
        self.assertEqual(self.children()[0]["state"], "succeeded")
        self.assertFalse(self.db.execute("SELECT FROM remote_posts").fetchone())

    def test_closed_gap_blocks_later_automatic_hints_but_not_new_posts(self):
        self.publish(row(count=2))
        self.http.return_value = {"status": row(count=None), "replies": []}
        jobs.process(self.db, self.lease())
        self.assertEqual(self.children()[0]["state"], "succeeded")
        self.assertEqual(self.http.call_count, 1)
        progress = self.db.execute(
            "SELECT reply_state,reported_replies FROM source_progress WHERE mode='status'"
        ).fetchone()
        self.assertEqual(progress, {"reply_state": "visible_only", "reported_replies": 2})
        self.db.execute("UPDATE jobs SET run_after=now() WHERE job_type='timeline'")
        self.publish(row(count=4), row("20"))
        jobs.schedule(self.db)
        self.assertEqual([task["payload"]["id"] for task in self.children()], ["10", "20"])

    def test_progress_without_a_completed_job_blocks_an_existing_candidate_after_restore(self):
        self.publish(row(count=2))
        self.db.execute("DELETE FROM jobs WHERE job_type='status'")
        self.db.execute("UPDATE reply_candidates SET requested=0")
        self.db.execute("""INSERT INTO source_progress(scope,provider,mode,target,state,reply_state,reported_replies)
                           VALUES ('restored:fxembed','fxembed','status','10','endpoint_exhausted','visible_only',1)""")
        jobs.schedule(self.db)
        self.assertEqual(self.children(), [])
        self.assertIsNone(jobs.claim(self.db, lane="source"))

    def test_personally_archived_post_is_not_used_for_a_public_supplement(self):
        parent = self.publish(row(count=0))
        self.db.execute(
            "INSERT INTO private_fx_progress(job_id,kind,subject,author_uid) VALUES (%s,'timeline','reader','9')",
            (parent,),
        )
        self.db.execute("INSERT INTO private_fx_items VALUES (%s,'10')", (parent,))
        self.db.execute("UPDATE jobs SET run_after=now() WHERE job_type='timeline'")
        self.publish(row(), row("11"))
        self.assertEqual([j["payload"]["id"] for j in self.children()], ["11"])

    def test_inconsistent_nested_copy_does_not_override_the_verified_root(self):
        self.publish(row())
        self.http.return_value = {
            "status": row(),
            "replies": [row("12", author="8", replying_to={"status":"10"}, quote=row(author="4"))],
        }
        jobs.process(self.db, self.lease())
        self.assertEqual(self.db.execute("SELECT author_user_id FROM posts WHERE post_id='10'").fetchone()
                         ["author_user_id"], "9")
        self.assertTrue(self.db.execute("SELECT FROM posts WHERE post_id='12'").fetchall())

    def test_owner_mismatch_cannot_attach_other_accounts_conversation(self):
        self.publish(row())
        self.http.return_value = {
            "status": row(author="4"),
            "replies": [row("12", author="8", replying_to={"status": "10"})],
        }
        job = self.lease()
        with self.assertRaises(SourceError) as err:
            jobs.process(self.db, job)
        jobs.handle_failure(self.db, job, err.exception)
        self.assertEqual(self.children()[0]["payload"]["retiredReason"], "root_author_mismatch")
        self.assertFalse(self.db.execute("SELECT FROM remote_posts WHERE post_id='10'").fetchall())
        self.db.execute("UPDATE jobs SET run_after=now() WHERE job_type='timeline'")
        self.publish(row(count=5))
        self.assertEqual(len(self.children()), 1)
        self.assertIsNone(self.db.execute("SELECT FROM posts WHERE post_id='12'").fetchone())

    def test_zero_conversation_limit_disables_creation(self):
        with patch.dict("os.environ", {"ARCHIVE_REPLY_QUEUE_LIMIT": "0"}):
            self.publish(row())
        jobs.schedule(self.db)
        self.assertFalse(self.children())
