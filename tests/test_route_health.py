from contextlib import nullcontext
from unittest import TestCase
from unittest.mock import patch

from worker import jobs, provider_limit, route_health, sources
from worker.crawl import dashboard
from worker.database import connect
from worker.ingest import queue
from worker.media import UpstreamError


class RouteHealthTests(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.transport = self.enterContext(patch("worker.sources.request_json"))
        self.enterContext(patch("worker.route_health.connect", return_value=nullcontext(self.db)))
        self.enterContext(route_health.monitor())

    def read(self, owner, cursor="opaque", route="statuses", secondary=False):
        return sources.fetch_page(
            "fxembed", "timeline", "id:" + owner, cursor, profile=route, secondary=secondary
        )

    def outage(self, route="statuses", cursor="opaque"):
        self.transport.side_effect = UpstreamError(500)
        for uid in ("11", "12", "13"):
            with self.assertRaises(UpstreamError):
                self.read(uid, cursor, route)
        self.transport.side_effect = None
        self.transport.return_value = {"results": []}

    def test_stalled_history_can_fill_media_once_without_reusing_cursor_or_overriding_limits(self):
        self.outage()
        self.db.execute("INSERT INTO targets(handle,user_id,source,state) VALUES ('folio','19','fxembed','syncing')")
        queue(self.db, "timeline", "folio", {
            "handle": "folio", "scope": "folio", "source": "fxembed",
            "profileRoute": "statuses", "anchorUserId": "19",
        })
        self.db.execute(
            "INSERT INTO source_progress(scope,state,cursor,pages) VALUES('folio:fxembed','in_progress','opaque',3)"
        )
        self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed', now()+interval '1 minute')")
        jobs.schedule(self.db)
        self.assertEqual(len(self.db.execute("SELECT FROM jobs").fetchall()), 1)
        self.db.execute("DELETE FROM provider_cooldowns")
        self.db.execute("UPDATE targets SET state='disabled'")
        jobs.schedule(self.db)
        self.assertEqual(len(self.db.execute("SELECT FROM jobs").fetchall()), 1)
        self.db.execute("UPDATE targets SET state='syncing'")
        jobs.schedule(self.db)
        jobs.schedule(self.db)
        self.assertEqual(len(self.db.execute("SELECT FROM jobs").fetchall()), 2)
        task = jobs.claim(self.db, lane="source")
        self.assertEqual(task["payload"]["recoveryRoute"], "media")
        self.assertNotIn("cursor", task["payload"])
        self.assertEqual(self.db.execute("SELECT cursor FROM source_progress").fetchone()["cursor"], "opaque")
        self.assertEqual(self.db.execute("SELECT attempts FROM jobs WHERE dedupe_key='folio'").fetchone()["attempts"], 0)
        self.assertEqual(self.transport.call_count, 3)

    def test_ongoing_failure_suppresses_only_its_route_and_page_class(self):
        self.outage()
        with self.assertRaises(route_health.Cooling):
            self.read("14")
        self.assertEqual(self.transport.call_count, 3)
        self.read("15", None)
        self.read("16", route="media")
        with patch.dict("os.environ", {"FXEMBED_SECONDARY_ORIGIN": "https://mirror.example.com"}):
            self.read("17", None, secondary=True)
        self.assertEqual(self.transport.call_count, 6)
        self.db.execute("update timeline_health set retry_at=now()-interval '1 second'")
        self.read("18")
        self.assertFalse(dashboard(self.db, {})["routeCooldowns"])

    def test_cooling_does_not_claim_or_consume_retry_budget(self):
        self.outage()
        queue(
            self.db,
            "timeline",
            "folio",
            {
                "handle": "folio",
                "scope": "folio",
                "source": "fxembed",
                "profileRoute": "statuses",
                "anchorUserId": "19",
            },
        )
        self.db.execute(
            "insert into source_progress(scope,state,cursor,pages) values('folio:fxembed','in_progress','opaque',3)"
        )
        self.db.execute("update jobs set last_error_code='http_500',attempts=3")
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        data = dashboard(self.db, {"filter": "retry"})
        self.assertEqual(len(data["routeCooldowns"]), 1)
        r = data["jobs"][0]
        self.assertEqual(r["attempts"], 3)
        self.assertEqual(r["runAfter"], r["routeCoolingUntil"])
        self.assertEqual(r["pages"], 3)
        self.assertNotIn("opaque", str(data))
        self.db.execute("update timeline_health set retry_at=now()-interval '1 second'")
        self.assertIsNotNone(jobs.claim(self.db, lane="source"))

    def test_global_deadline_is_visible_without_an_account_and_clears_on_expiry(self):
        self.assertIsNone(dashboard(self.db, {})["providerCoolingUntil"])
        until = self.db.execute(
            """insert into provider_cooldowns values ('fxembed', now()+interval '12 minutes')
               returning retry_at"""
        ).fetchone()["retry_at"]
        self.assertEqual(dashboard(self.db, {})["providerCoolingUntil"], until.isoformat())
        self.db.execute("update provider_cooldowns set retry_at=now()-interval '1 second'")
        self.assertIsNone(dashboard(self.db, {})["providerCoolingUntil"])

    def test_healthy_alternative_replaces_only_first_page(self):
        self.outage("replies", None)
        self.assertEqual(sources.anchored_page("18", None, None)[2], "statuses")
        self.assertNotIn("with_replies", self.transport.call_args.args[1])
        self.assertEqual(self.transport.call_count, 4)

    def test_all_routes_cooling_make_no_call_but_a_real_failure_counts(self):
        self.outage("replies", None)
        self.outage("statuses", None)
        self.transport.reset_mock()
        self.transport.side_effect = UpstreamError(502)
        with self.assertRaises(UpstreamError) as err:
            sources.anchored_page("19", None, None)
        self.assertEqual(err.exception.status, 502)
        self.assertEqual(self.transport.call_count, 1)
        # The failed media request above already counts as the first owner.
        for uid in ("20", "21"):
            with self.assertRaises(UpstreamError):
                self.read(uid, None, "media")
        self.transport.reset_mock()
        with self.assertRaises(route_health.Cooling):
            sources.anchored_page("19", None, None)
        self.transport.assert_not_called()

    def test_cooling_final_alternative_does_not_erase_a_transient_failure(self):
        self.outage("media", None)
        self.transport.side_effect = [UpstreamError(500), UpstreamError(404)]
        with self.assertRaises(UpstreamError) as err:
            sources.anchored_page("20", None, None)
        self.assertEqual(err.exception.status, 500)

    def test_a_single_missing_route_cannot_confirm_absence_while_others_cool(self):
        self.outage("replies", None)
        self.outage("statuses", None)
        self.transport.side_effect = UpstreamError(404)
        with self.assertRaises(sources.SourceError) as err:
            sources.anchored_page("21", None, None)
        self.assertTrue(err.exception.retryable)

    @patch("worker.pool_client.enabled", return_value=True)
    def test_missing_media_during_feed_outage_hands_off_an_unverified_first_account(self, _):
        from worker.crawl import enqueue
        from worker.ingest import FIRST_CAPTURE

        self.outage("replies", None)
        self.outage("statuses", None)
        enqueue(self.db, [("handle", "folio")])
        self.transport.side_effect = UpstreamError(404)
        job = jobs.claim(self.db, lane="source")
        with self.assertRaises(sources.SourceError) as caught:
            jobs.process(self.db, job)
        jobs.handle_failure(self.db, job, caught.exception)
        row = self.db.execute("SELECT attempts,run_after>now() AS waiting FROM jobs WHERE job_type='timeline'").fetchone()
        self.assertEqual(row, {"attempts": 1, "waiting": True})
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.assertIsNone(self.db.execute("SELECT 1 FROM remote_accounts").fetchone())
        other = jobs.claim(self.db, lane="pool")
        self.assertIsNotNone(other)
        self.assertEqual((other["job_id"], other["priority"]), (job["job_id"], FIRST_CAPTURE))
        self.assertFalse(other["payload"].get("byHandle"))

    @patch("worker.pool_client.enabled", return_value=True)
    def test_old_first_capture_needs_an_actual_missing_listing_during_a_local_outage(self, _):
        from worker.crawl import enqueue

        self.outage("statuses", None)
        enqueue(self.db, [("handle", "folio")])
        job = jobs.claim(self.db, lane="source")
        jobs.release(self.db, job, "ready", 300, "invalid_response")
        jobs.recover_scheduled_jobs(self.db)
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.db.execute("""INSERT INTO queue_job_sources(
            job_id,source,requests,failed,limited,saved_pages,added,last_at,last_route,last_status,last_ok)
            VALUES (%s,'official',3,3,0,0,0,clock_timestamp(),'media',404,false)""", (job["job_id"],))
        jobs.recover_scheduled_jobs(self.db)
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        other = jobs.claim(self.db, lane="pool")
        self.assertIsNotNone(other)
        self.assertEqual(other["attempts"], 1)
        self.assertEqual(other["run_after"], self.db.execute(
            "SELECT now()+interval '300 seconds' AS next"
        ).fetchone()["next"])

    def test_yield_one_probe_then_back_off_if_still_unhealthy(self):
        self.outage()
        self.db.execute("update timeline_health set retry_at=now()-interval '1 second'")
        self.transport.side_effect = UpstreamError(502)
        with self.assertRaises(UpstreamError):
            self.read("17")
        with self.assertRaises(route_health.Cooling):
            self.read("18")
        self.assertEqual(self.transport.call_count, 4)
        self.assertEqual(self.local_delay(), 120)
        for delay in (180, 300, 300):
            self.db.execute("update timeline_health set retry_at=now()-interval '1 second'")
            with self.assertRaises(UpstreamError):
                self.read("19")
            self.assertEqual(self.local_delay(), delay)

    def local_delay(self):
        return self.db.execute(
            "select round(extract(epoch from retry_at-last_failure)) as delay from timeline_health where route='statuses' and pagination"
        ).fetchone()["delay"]

    def test_local_errors_are_labelled_and_only_one_probe_can_run(self):
        self.outage()
        self.assertEqual(self.local_delay(), 60)
        info = dashboard(self.db, {})["routeCooldowns"][0]
        self.assertEqual(info["lastError"], "http_500")
        self.assertFalse(info["probing"])
        self.assertIsNone(dashboard(self.db, {})["providerCoolingUntil"])
        self.db.execute("update timeline_health set retry_at=now()-interval '1 second'")

        def inspect(*args):
            self.assertTrue(dashboard(self.db, {})["routeCooldowns"][0]["probing"])
            with self.assertRaises(route_health.Cooling):
                self.read("16")
            return {"results": []}

        self.transport.side_effect = inspect
        self.read("15")
        self.assertFalse(dashboard(self.db, {})["routeCooldowns"])

    def test_network_and_timeout_are_not_provider_limits(self):
        for error, expected in [(TimeoutError(), "timeout"), (OSError(), "network")]:
            self.db.execute("DELETE FROM timeline_health")
            self.transport.side_effect = error
            for uid in ("10", "11", "12"):
                with self.assertRaises(OSError):
                    self.read(uid)
            self.assertEqual(dashboard(self.db, {})["routeCooldowns"][0]["lastError"], expected)

    def test_provider_deadline_is_independent_of_local_recovery(self):
        self.db.execute(
            "insert into provider_cooldowns values ('fxembed', now()+interval '2 hours')"
        )
        until = dashboard(self.db, {})["providerCoolingUntil"]
        self.outage()
        self.db.execute("update timeline_health set retry_at=now()-interval '1 second'")
        self.transport.side_effect = UpstreamError(503, 7200)
        with self.assertRaises(UpstreamError):
            self.read("99")
        self.assertEqual(dashboard(self.db, {})["providerCoolingUntil"], until)
        self.assertFalse(dashboard(self.db, {})["routeCooldowns"])

    def test_unsent_or_denied_probe_releases_only_its_temporary_lease(self):
        self.outage()
        deadline = self.db.execute(
            "INSERT INTO provider_cooldowns VALUES ('fxembed', now()+interval '15 seconds') RETURNING retry_at"
        ).fetchone()["retry_at"]
        for exc in (
            provider_limit.Waiting(deadline),
            sources.SourceError("Denied", "profile_protected"),
            sources.SourceError("Bad response", "invalid_response", retryable=True),
        ):
            with self.subTest(error=type(exc).__name__):
                self.db.execute("UPDATE timeline_health SET retry_at=now()-interval '1 second'")
                self.transport.side_effect = exc
                with self.assertRaises(type(exc)):
                    self.read("17")
                row = self.db.execute(
                    "SELECT probing,level,retry_at>clock_timestamp() blocked FROM timeline_health"
                ).fetchone()
                self.assertEqual(row, {"probing": False, "level": 1, "blocked": False})
                self.assertEqual(dashboard(self.db, {})["providerCoolingUntil"], deadline.isoformat())

    def test_late_denial_cannot_cancel_another_workers_probe(self):
        self.outage()
        self.db.execute("UPDATE timeline_health SET retry_at=now()-interval '1 second'")

        def superseded(*args):
            self.db.execute("UPDATE timeline_health SET retry_at=clock_timestamp()+interval '60 seconds'")
            raise sources.SourceError("Denied", "profile_protected")

        self.transport.side_effect = superseded
        with self.assertRaises(sources.SourceError):
            self.read("17")
        self.assertTrue(dashboard(self.db, {})["routeCooldowns"][0]["probing"])

    def test_one_owner_and_auth_or_rate_errors_do_not_trip_shared_breaker(self):
        for code in (500, 500, 500, 500, 404, 401, 403, 429, 410):
            self.transport.side_effect = UpstreamError(code)
            with self.assertRaises(UpstreamError):
                self.read("14")
        self.assertFalse(dashboard(self.db, {})["routeCooldowns"])

    def checkpoint(self, uid, *, attempts=0, route="statuses", page=True, by_handle=False):
        name = "owner" + uid
        scope = name + route
        self.db.execute(
            """INSERT INTO targets(handle,user_id,source,state)
               VALUES (%s,%s,'fxembed','waiting') ON CONFLICT DO NOTHING""",
            (name, uid),
        )
        queue(self.db, "timeline", scope, {
            "source": "fxembed", "handle": name, "anchorUserId": uid, "scope": scope,
            "profileRoute": route, "recoveryRoute": route, "backlog": True, "byHandle": by_handle,
        })
        if page:
            self.db.execute(
                """INSERT INTO source_progress(scope,cursor,state,pages)
                   VALUES (%s,%s,'in_progress',4)""", (scope + ":fxembed", "token-" + uid),
            )
        if attempts:
            self.db.execute(
                """UPDATE jobs SET attempts=%s,last_error_code='http_500',
                          run_after=now()-interval '1 hour' WHERE dedupe_key=%s""",
                (attempts, scope),
            )

    def test_expired_route_probes_clean_page_then_returns_to_oldest_checkpoint(self):
        self.outage()
        self.checkpoint("11", attempts=3)
        self.checkpoint("12")
        self.checkpoint("14")
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.db.execute("UPDATE timeline_health SET retry_at=now()-interval '1 second'")
        self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed',now()+interval '2 minutes')")
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.db.execute("DELETE FROM provider_cooldowns")
        probe = jobs.claim(self.db, lane="source")
        self.assertEqual(probe["payload"]["anchorUserId"], "14")
        jobs.process(self.db, probe)
        self.assertEqual(self.transport.call_args.args[1]["cursor"], "token-14")
        self.assertFalse(self.db.execute("SELECT FROM timeline_health").fetchone())
        retry = jobs.claim(self.db, lane="source")
        self.assertEqual((retry["payload"]["anchorUserId"], retry["attempts"]), ("11", 4))
        jobs.process(self.db, retry)
        self.assertEqual(self.transport.call_args.args[1]["cursor"], "token-11")

    def test_repeated_probe_failure_rotates_owners_and_keeps_per_job_backoff(self):
        self.outage()
        self.checkpoint("14", attempts=2)
        self.checkpoint("11", attempts=2)
        self.db.execute("UPDATE timeline_health SET retry_at=now()-interval '1 second'")
        probe = jobs.claim(self.db, lane="source")
        self.assertEqual(probe["payload"]["anchorUserId"], "14")
        self.transport.side_effect = UpstreamError(500)
        with self.assertRaises(UpstreamError) as failed:
            jobs.process(self.db, probe)
        jobs.handle_failure(self.db, probe, failed.exception)
        row = self.db.execute(
            """SELECT j.attempts,j.run_after>now() delayed,p.cursor
               FROM jobs j JOIN source_progress p ON p.scope=j.dedupe_key||':fxembed'
               WHERE j.job_id=%s""", (probe["job_id"],),
        ).fetchone()
        self.assertEqual(row, {"attempts": 3, "delayed": True, "cursor": "token-14"})
        self.assertEqual(self.local_delay(), 120)
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.db.execute("UPDATE timeline_health SET retry_at=now()-interval '1 second'")
        self.db.execute("UPDATE jobs SET run_after=now()-interval '2 hours' WHERE job_id=%s", (probe["job_id"],))
        other = jobs.claim(self.db, lane="source")
        self.assertEqual(other["payload"]["anchorUserId"], "11")

    def test_recent_failures_interleave_clean_pages_without_waiting_for_an_outage(self):
        self.transport.side_effect = UpstreamError(500)
        with self.assertRaises(UpstreamError):
            self.read("11")
        self.checkpoint("12", attempts=1)
        self.checkpoint("13")
        task = jobs.claim(self.db, lane="source")
        self.assertEqual(task["payload"]["anchorUserId"], "13")
        self.transport.side_effect = None
        self.transport.return_value = {"results": []}
        jobs.process(self.db, task)
        self.assertEqual(jobs.claim(self.db, lane="source")["payload"]["anchorUserId"], "12")

    def test_probe_rank_respects_page_class_and_same_account_mutex(self):
        self.outage()
        self.checkpoint("11", attempts=1, page=False)
        self.checkpoint("12", page=False)
        self.checkpoint("11", route="replies")
        with patch.dict("os.environ", {"ARCHIVE_SOURCE_WORKERS": "2"}):
            first = jobs.claim(self.db, lane="source")
            self.assertEqual(first["payload"]["anchorUserId"], "11")
            other = jobs.claim(self.db, lane="source")
            self.assertEqual(other["payload"]["anchorUserId"], "12")
            self.assertIsNone(jobs.claim(self.db, lane="source"))

    def test_only_one_lease_enters_expired_route_while_other_reads_keep_moving(self):
        self.outage()
        self.db.execute("UPDATE timeline_health SET retry_at=now()-interval '1 second'")
        for uid in range(20, 51):
            self.checkpoint(str(uid))
        probe = jobs.claim(self.db, lane="source")
        self.assertIsNotNone(probe)
        # The probe has not left the scheduler yet. Other slots should still
        # be available for independent heads, media and unrelated readers.
        self.checkpoint("81", page=False)
        self.checkpoint("82", route="media")
        others = [jobs.claim(self.db, lane=lane) for lane in ("source", "archive")]
        self.assertEqual({row["payload"]["anchorUserId"] for row in others}, {"81", "82"})
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.assertEqual(self.db.execute("SELECT sum(attempts) n FROM jobs").fetchone()["n"], 3)
        jobs.process(self.db, probe)
        self.assertIsNotNone(jobs.claim(self.db, lane="source"))

    def test_concurrent_probe_wait_does_not_freeze_a_page_after_recovery(self):
        self.checkpoint("21")
        self.checkpoint("22")
        # An outage can start after both jobs were leased. The second
        # transport fence must still protect the single recovery probe.
        probe = jobs.claim(self.db, lane="source")
        other = jobs.claim(self.db, lane="source")
        self.outage()
        self.db.execute("UPDATE timeline_health SET retry_at=now()-interval '1 second'")
        self.transport.reset_mock()
        with route_health.watch(False, "statuses", "token-21", "id:21"):
            with self.assertRaises(route_health.Cooling) as wait:
                jobs.process(self.db, other)
            jobs.handle_failure(self.db, other, wait.exception)
            self.assertIsNone(jobs.claim(self.db, lane="source"))
            self.transport.assert_not_called()
        self.assertNotEqual(probe["job_id"], other["job_id"])
        resumed = jobs.claim(self.db, lane="source")
        self.assertIsNotNone(resumed)
        self.assertEqual((resumed["job_id"], resumed["attempts"]), (other["job_id"], 1))

    def test_mirror_cooling_race_does_not_postpone_the_official_checkpoint(self):
        self.checkpoint("21", attempts=2)
        with patch.dict("os.environ", {"FXEMBED_SECONDARY_ORIGIN": "https://mirror.example.com"}):
            mirror = jobs.claim(self.db, lane="mirror")
            mirror["_mirrorLease"] = True
            self.db.execute("""INSERT INTO timeline_health(source,route,pagination,level,retry_at)
                             VALUES ('mirror','statuses',false,1,now()+interval '1 minute')""")
            with self.assertRaises(route_health.Cooling) as wait:
                jobs.process_mirror(self.db, mirror)
            jobs.handle_failure(self.db, mirror, wait.exception)
            self.transport.assert_not_called()
            self.assertIsNone(jobs.claim(self.db, lane="mirror"))
            resumed = jobs.claim(self.db, lane="source")
            self.assertIsNotNone(resumed)
            self.assertEqual((resumed["job_id"], resumed["attempts"]), (mirror["job_id"], 3))

    def test_unpinned_head_still_waits_when_all_first_page_options_are_blocked(self):
        for route in ("replies", "statuses", "media"):
            self.outage(route=route, cursor=None)
        self.db.execute(
            "INSERT INTO targets(handle,user_id,source,state) VALUES ('owner21','21','fxembed','syncing')"
        )
        queue(self.db, "timeline", "head", {
            "handle": "owner21", "scope": "head", "source": "fxembed", "anchorUserId": "21",
        })
        head = jobs.claim(self.db, lane="source")
        self.transport.reset_mock()
        with self.assertRaises(route_health.Cooling) as wait:
            jobs.process(self.db, head)
        jobs.handle_failure(self.db, head, wait.exception)
        self.transport.assert_not_called()
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        row = self.db.execute("SELECT run_after, attempts FROM jobs").fetchone()
        self.assertEqual((row["run_after"], row["attempts"]), (wait.exception.until, 0))
