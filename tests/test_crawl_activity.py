from contextlib import nullcontext
from datetime import timedelta
from unittest import TestCase
from unittest.mock import patch

from worker.api import app
from worker.crawl import PAGE_SIZE
from worker.database import connect
from worker.ingest import FIRST_CAPTURE, queue
from worker.jobs import claim


class CrawlActivityTests(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.enterContext(
            patch("worker.api.connect", return_value=nullcontext(self.db))
        )
        self.enterContext(patch("worker.api.private_fx.dashboard", return_value={}))
        self.client = app.test_client()
        self.now = self.db.execute("SELECT now() AS t").fetchone()["t"]

    def dashboard(self, **params):
        response = self.client.get("/api/crawl", query_string=params)
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        activity = body["activity"]
        self.assertEqual(activity["retrying"], body["retryCount"])
        self.assertEqual(
            activity["running"] + activity["queued"] + activity["retrying"],
            body["counts"]["active"],
        )
        return body

    def status(self, key):
        queue(self.db, "status", key, {"source": "fxembed", "id": key})

    def test_saved_head_and_active_history_are_not_a_full_sync_or_another_owners_work(self):
        self.db.execute("""INSERT INTO targets(handle,source,state,user_id,head_ids)
            VALUES ('folio','fxembed','syncing','9',ARRAY['51','50']), ('newer','fxembed','syncing',NULL,'{}')""")
        for scope, owner, more in (("open", "9", {}), ("old", "8", {}), ("hidden", "9", {"privateUid": "9"}),
                                   ("inactive", "9", {})):
            queue(self.db, "timeline", scope, {"handle": "folio", "anchorUserId": owner, "backlog": True,
                                              "source": "fxembed", "scope": scope, **more})
        self.db.execute("UPDATE jobs SET state='succeeded' WHERE dedupe_key='inactive'")
        rows = {row["handle"]: row for row in self.dashboard()["targets"]}
        self.assertTrue(rows["folio"]["headSaved"])
        self.assertEqual(rows["folio"]["historyJobs"], 1)
        self.assertIsNone(rows["folio"]["lastSuccess"])
        self.assertNotIn("head_ids", rows["folio"])
        self.assertFalse(rows["newer"]["headSaved"])
        self.assertEqual(rows["newer"]["historyJobs"], 0)
        self.db.execute("UPDATE jobs SET state='paused' WHERE dedupe_key='open'")
        self.assertFalse(any(row["historyJobs"] for row in self.dashboard()["targets"]))

    def test_partial_pool_progress_belongs_only_to_the_active_owner(self):
        self.db.execute("""INSERT INTO targets(handle,source,state,user_id)
            VALUES ('folio','fxembed','syncing','9')""")
        for key, extra, uid in (("right", {}, "9"), ("others", {}, "8"),
                                ("login", {"privateUid": "9"}, "9"), ("history", {"backlog": True}, "9"),
                                ("stale", {"anchorUserId": "8"}, "9")):
            queue(self.db, "timeline", key, {
                "handle": "folio", "source": "fxembed", "userId": None, **extra,
                "pool": {"uid": uid, "added": 77 if key == "right" else 88, "pages": 4, "paged": True},
            })
        row = self.dashboard()["targets"][0]
        self.assertEqual(row["poolAdded"], 77)
        self.assertFalse(row["headSaved"])
        self.assertIsNone(row["lastSuccess"])
        self.db.execute("UPDATE jobs SET state='succeeded' WHERE dedupe_key='right'")
        self.assertEqual(self.dashboard()["targets"][0]["poolAdded"], 0)

    def test_first_filter_matches_claim_priority_including_a_resolved_profile(self):
        from worker.crawl import enqueue
        enqueue(self.db, [("handle", "folio"), ("status", "21"), ("status", "22")])
        self.db.execute("""UPDATE jobs SET payload=payload||'{"pool":{"profile":true}}'::jsonb
                           WHERE job_type='timeline'""")
        self.db.execute("""UPDATE jobs SET attempts=1,last_error_code='http_500',run_after=now()+interval '1 hour'
                           WHERE payload->>'id'='22'""")
        self.db.execute("""UPDATE jobs SET state='leased',lease_owner='pool-worker',lease_until=now()+interval '1 min'
                           WHERE payload->>'id'='21'""")
        for n, options in enumerate(({"replyQueue": True}, {"replyRechecks": 1}, {"manualSnapshot": True}), 30):
            queue(self.db, "status", str(n), {"source": "fxembed", "id": str(n), **options})
        queue(self.db, "timeline", "timed", {"source": "fxembed", "handle": "scheduled", "recent": True})
        queue(self.db, "timeline", "deep", {"source": "fxembed", "handle": "history", "backlog": True,
                                                "pool": {"pages": 4}})
        data = self.dashboard()
        b = data["breakdown"]
        self.assertEqual((b["fresh"], b["continuing"]), (1, 1))
        self.assertEqual(b["otherQueued"], 4)
        self.assertEqual(data["breakdown"]["first"], 3)
        self.assertEqual(b["fresh"] + b["continuing"] + b["otherQueued"], data["activity"]["queued"])
        page = self.dashboard(filter="first")
        self.assertEqual({row["target"] for row in page["jobs"]}, {"folio", "21", "22"})
        self.assertTrue(all(row["firstCapture"] for row in page["jobs"]))
        self.assertTrue(next(row for row in page["jobs"] if row["target"] == "folio")["hasProgress"])
        self.assertEqual(page["pages"], 1)
        self.db.execute("UPDATE jobs SET state='succeeded',lease_owner=NULL,lease_until=NULL WHERE priority=%s", (FIRST_CAPTURE,))
        page = self.dashboard(filter="first")
        self.assertEqual((page["jobs"], page["breakdown"]["first"]), ([], 0))
        self.assertEqual(page["breakdown"]["fresh"], 0)

    def test_live_subsets_and_off_page_tracking_only_include_visible_jobs(self):
        for i in range(1, PAGE_SIZE+4):
            queue(self.db, "status", str(i), {"source": "fxembed", "id": str(i)}, priority=FIRST_CAPTURE)
        leased = claim(self.db, lane="source")
        self.db.execute("INSERT INTO exclusions(post_id) VALUES ('2')")
        hidden = self.db.execute("SELECT job_id FROM jobs WHERE dedupe_key='2'").fetchone()["job_id"]
        data = self.dashboard(filter="queued", watch=f"{leased['job_id']},{hidden}")
        self.assertEqual(data["pages"], 2)
        self.assertEqual(len(data["jobs"]), PAGE_SIZE)
        self.assertEqual([j["id"] for j in data["watched"]], [str(leased["job_id"])])
        off_page = self.dashboard(filter="queued")
        self.assertEqual(off_page["watched"], [])
        self.assertEqual(off_page["currentWork"], {"official": {
            "id": str(leased["job_id"]), "mode": "status", "handle": None, "pages": 0,
        }})
        self.assertEqual(self.dashboard(filter="running")["jobs"][0]["queueStage"], "running")
        self.assertEqual(data["breakdown"]["fresh"], PAGE_SIZE+1)
        for bad in ("1,x", "1,0","9"*30,",".join(["1"]*50)):
            self.assertEqual(self.client.get("/api/crawl", query_string={"watch": bad}).status_code, 400)

    @patch("worker.crawl.pool_client.enabled", return_value=True)
    def test_ready_sources_during_official_cooldown_match_claim_without_stealing_a_job(self, enabled):
        self.db.execute("INSERT INTO targets(handle,source,state) VALUES ('fresh','fxembed','syncing')")
        queue(self.db, "timeline", "fresh", {"source": "fxembed", "handle": "fresh"})
        for key in ("20", "21", "22", "23"):
            self.status(key)
        self.db.execute("UPDATE jobs SET run_after=now()+interval '3 minutes' WHERE dedupe_key='22'")
        self.db.execute("""UPDATE jobs SET payload=payload||'{"pool":{"status":true,"paged":true}}'::jsonb
                           WHERE dedupe_key='23'""")
        self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed',now()+interval '10 minutes')")
        self.db.execute("INSERT INTO public_target_holds VALUES ('fxembed','post:21',now()+interval '15 minutes')")
        data = self.dashboard()
        rows = {job["target"]: job for job in data["jobs"]}
        self.assertEqual((data["breakdown"]["queuedDue"], data["breakdown"]["queuedCooling"]), (2, 3))
        self.assertEqual(data["activity"]["nextQueuedAt"], self.now.isoformat())
        self.assertEqual(data["runningSources"]["pool"], 0)
        for name in ("fresh", "20"):
            self.assertEqual(rows[name]["readySources"], ["pool"])
            self.assertEqual(rows[name]["queueStage"], "new")
            self.assertEqual(rows[name]["runAfter"], self.now.isoformat())
        for name in ("21", "22", "23"):
            self.assertFalse(rows[name]["readySources"])
            self.assertEqual(rows[name]["queueStage"], "cooling")
        self.assertTrue(rows["21"]["targetLimited"])
        self.assertEqual(rows["21"]["runAfter"], (self.now+timedelta(minutes=15)).isoformat())
        self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed_pool',now()+interval '1 minute')")
        self.assertEqual(self.dashboard()["breakdown"]["queuedCooling"], 5)
        self.db.execute("DELETE FROM provider_cooldowns WHERE provider='fxembed_pool'")
        taken = claim(self.db, lane="pool", pool_slots=6)
        self.assertEqual({j["dedupe_key"] for j in taken}, {"20", "fresh"})

    @patch("worker.crawl.pool_client.enabled", return_value=True)
    def test_alternate_on_route_cooling_is_counted_once_and_not_reported_as_running(self, enabled):
        self.db.execute("INSERT INTO targets(handle,user_id,source,state) VALUES ('folio','9','fxembed','syncing')")
        queue(self.db, "timeline", "folio", {"source": "fxembed", "handle": "folio", "profileRoute": "statuses"})
        self.db.execute("""INSERT INTO timeline_health(source,route,pagination,retry_at)
                           VALUES ('official','statuses',false,now()+interval '10 minutes')""")
        data = self.dashboard(filter="queued")
        self.assertEqual(data["breakdown"]["queuedDue"], 1)
        self.assertEqual(data["breakdown"]["queuedCooling"], 0)
        self.assertIsNone(data["jobs"][0]["routeCoolingUntil"])
        self.assertEqual(data["jobs"][0]["readySources"], ["pool"])
        self.assertEqual(data["currentWork"], {})

    @patch("worker.crawl.pool_client.enabled", return_value=True)
    def test_pool_continuation_beats_stale_error_and_official_cooldown(self, enabled):
        queue(self.db, "timeline", "old", {"source": "fxembed", "handle": "folio", "profileRoute": "statuses",
              "scope": "old", "anchorUserId": "9", "pool": {"uid":"9","route":"statuses",
              "next": "p1."+("VERYSECRET"*10), "holdUntil":int(self.now.timestamp())+60, "added":4,"pages":8}})
        self.db.execute("UPDATE jobs SET attempts=4,last_error_code='http_500',run_after=now()+interval '5 minutes'")
        self.db.execute("INSERT INTO source_progress(scope,state,cursor,pages) VALUES ('old:fxembed','test','old-secret',1)")
        self.db.execute("""INSERT INTO timeline_health(source,route,pagination,retry_at)
                       VALUES ('official','statuses',true,now()+interval '1 hour')""")
        data = self.dashboard()
        row = data["jobs"][0]
        self.assertEqual((row["requestSource"],row["queueStage"]),("pool","continue"))
        self.assertTrue(row["poolProgress"]["hasMore"])
        self.assertTrue(row["poolProgress"]["preferred"])
        self.assertEqual(row["poolProgress"]["pages"],8)
        self.assertEqual(data["breakdown"]["continuing"],1)
        self.assertEqual(data["retryCount"],0)
        self.assertIsNone(row["routeCoolingUntil"])
        self.assertNotIn("SECRET", str(data))
        self.assertNotIn("old-secret", str(data))
        enabled.return_value=False
        cold = self.dashboard(filter="retry")
        self.assertEqual(cold["breakdown"]["retryCooling"],1)
        self.assertEqual(cold["jobs"][0]["queueStage"],"cooling")

    @patch("worker.crawl.pool_client.enabled", return_value=True)
    def test_pool_pauses_show_scope_without_pin_or_provider_cooldown(self, _):
        queue(self.db, "status", "21", {"source": "fxembed", "id": "21", "pool": {
            "next": "p1."+"a"*65, "holdUntil": int(self.now.timestamp())+60, "ranking":"likes", "post": "21",
        }})
        self.db.execute("""INSERT INTO provider_cooldowns VALUES
            ('fxembed_pool:conversation',now()+interval '2 minutes'),
            ('fxembed_pool:pace:conversation',now()+interval '12 seconds'),
            ('fxembed_pool:pace:media',now()+interval '8 seconds'),
            ('fxembed_pool:articles',now()-interval '1 second'),
            ('fxembed_pool:ignored',now()+interval '1 hour')""")
        data = self.dashboard()
        self.assertIsNone(data["poolCoolingUntil"])
        self.assertEqual(data["jobs"][0]["requestSource"], "official")
        self.assertCountEqual(
            [(r["source"], r["route"], r["pacing"]) for r in data["routeCooldowns"]],
            [("pool", "conversation", False), ("pool", "media", True)],
        )

    @patch("worker.crawl.pool_client.enabled", return_value=True)
    def test_fractional_pool_deadline_does_not_report_a_ready_ticket(self, _):
        queue(self.db, "status", "21", {"source": "fxembed", "id": "21", "pool": {
            "next": "p1."+"a"*65, "retryAt": int(self.now.timestamp())+60.125, "ranking":"likes", "post": "21",
        }})
        self.db.execute("""INSERT INTO provider_cooldowns VALUES
            ('fxembed',now()+interval '2 minutes')""")
        data = self.dashboard(filter="queued")
        self.assertEqual(data["breakdown"]["queuedCooling"], 1)
        self.assertEqual(data["jobs"][0]["queueStage"], "cooling")
        self.assertEqual(data["jobs"][0]["readySources"], [])

    def test_mirror_lease_and_pinned_pages_use_their_own_cooldown(self):
        self.enterContext(patch.dict("os.environ", {"FXEMBED_SECONDARY_ORIGIN": "https://mirror.test"}))
        for key in ("10", "11", "12", "13"):
            queue(self.db, "status", key, {
                "scope": key, "source": "fxembed", "id": key, "mirrorCursor": True,
            })
        self.db.execute("""INSERT INTO source_progress(scope,state,cursor)
            VALUES ('10:fxembed','partial','PRIVATE-CURSOR'),('11:fxembed','partial',NULL)""")
        self.db.execute("""UPDATE jobs SET state='leased',lease_until=now()+interval '5 minutes',
            lease_owner=CASE WHEN dedupe_key='12' THEN 'mirror-SECRET' ELSE 'SECRET' END
            WHERE dedupe_key IN ('12','13')""")
        self.db.execute("""INSERT INTO provider_cooldowns(provider,retry_at) VALUES
            ('fxembed',now()+interval '2 hours'),('fxembed_mirror',now()+interval '1 hour')""")
        data = self.dashboard()
        actual = {row["target"]: row for row in data["jobs"]}
        official = (self.now + timedelta(hours=2)).isoformat()
        mirror = (self.now + timedelta(hours=1)).isoformat()
        self.assertEqual(data["providerCoolingUntil"], official)
        self.assertEqual(data["mirrorCoolingUntil"], mirror)
        self.assertEqual(data["runningSources"], {"official": 1, "mirror": 1, "pool": 0})
        self.assertEqual(data["activity"]["nextQueuedAt"], mirror)
        for key, source, until in (
            ("10", "mirror", mirror), ("11", "official", official),
            ("12", "mirror", mirror), ("13", "official", official),
        ):
            self.assertEqual(actual[key]["requestSource"], source)
            self.assertEqual(actual[key]["runAfter"], until)
            self.assertEqual(actual[key]["provider"], "fxembed")
        self.assertNotIn("SECRET", str(data))
        self.assertNotIn("PRIVATE-CURSOR", str(data))
        with patch.dict("os.environ", {"FXEMBED_MIRROR_ENABLED": "0"}):
            switched = self.dashboard()
        rows = {row["target"]: row for row in switched["jobs"]}
        self.assertEqual(rows["10"]["requestSource"], "official")
        self.assertEqual(rows["10"]["runAfter"], official)
        self.assertEqual(rows["12"]["requestSource"], "mirror")
        self.assertEqual(switched["activity"]["nextQueuedAt"], official)
        self.assertFalse(switched["dualSource"])
        self.db.execute("DELETE FROM provider_cooldowns WHERE provider='fxembed'")
        data = self.dashboard()
        self.assertIsNone(data["providerCoolingUntil"])
        self.assertEqual(data["mirrorCoolingUntil"], mirror)
        self.assertEqual(data["activity"]["nextQueuedAt"], self.now.isoformat())

    def test_automatic_pool_limits_show_only_the_verified_local_totals(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from worker import media_queue

        marker = Path(self.enterContext(TemporaryDirectory())) / "capacity.json"
        self.enterContext(patch.object(media_queue, "CAPACITY", marker))
        self.enterContext(patch("worker.crawl.pool_client.enabled", return_value=True))
        env = self.enterContext(patch.dict("os.environ", ARCHIVE_POOL_WORKERS="auto", ARCHIVE_POOL_RPM="auto"))
        self.addCleanup(media_queue.pool_ceiling.cache_clear)

        def inspect_marker(content):
            marker.write_text(content)
            media_queue.pool_ceiling.cache_clear()
            info = self.dashboard()
            return info["poolWorkers"], info["poolRpm"], info["poolCapacity"]

        auto = {"accounts": 5, "workersAuto": True, "rpmAuto": True, "capped": False}
        self.assertEqual(inspect_marker('{"accounts":5,"maxInFlight":30,"totalLimit":3750}'), (30, 3750, auto))
        marker.unlink()
        self.assertEqual(self.dashboard()["poolCapacity"], auto)
        self.assertEqual(inspect_marker('{"accounts":7,"maxInFlight":42,"totalLimit":5250}'),
                         (32, 5250, dict(auto, accounts=7, capped=True)))
        self.assertEqual(inspect_marker('{"accounts":7,"maxInFlight":42,"totalLimit":5250,"token":"SECRET"}'),
                         (2, 200, dict(auto, accounts=None)))
        env["ARCHIVE_POOL_WORKERS"] = "9"
        self.assertEqual(inspect_marker('{"accounts":5,"maxInFlight":30,"totalLimit":3750}'),
                         (9, 3750, dict(auto, workersAuto=False)))
        with patch("worker.crawl.pool_client.enabled", return_value=False):
            self.assertIsNone(self.dashboard()["poolCapacity"])
        env["ARCHIVE_POOL_RPM"] = "450"
        self.assertIsNone(self.dashboard()["poolCapacity"])

    @patch("worker.crawl.pool_client.enabled", return_value=True)
    def test_pool_is_a_public_lease_not_a_permanent_source(self, enabled):
        self.status("26")
        self.status("27")
        self.db.execute("""UPDATE jobs SET state='leased',lease_until=now()+interval '1 minute',
            lease_owner='pool-SECRET' WHERE dedupe_key='26'""")
        self.db.execute("""INSERT INTO provider_cooldowns(provider,retry_at) VALUES
            ('fxembed_pool',now()+interval '30 minutes')""")
        until = (self.now + timedelta(minutes=30)).isoformat()
        with patch.dict("os.environ", ARCHIVE_SOURCE_WORKERS="24", ARCHIVE_FXEMBED_RPM="1000",
                        ARCHIVE_POOL_WORKERS="6", ARCHIVE_POOL_RPM="500", ARCHIVE_POOL_ARTICLES="1"):
            data = self.dashboard()
        self.assertTrue(data["poolEnabled"])
        self.assertTrue(data["poolArticles"])
        self.assertEqual(data["sourceWorkers"], 24)
        self.assertEqual(data["officialInterval"], 0.06)
        self.assertEqual(data["poolWorkers"], 6)
        self.assertEqual(data["poolRpm"], 500)
        self.assertEqual(data["poolCoolingUntil"], until)
        self.assertIsNone(data["providerCoolingUntil"])
        self.assertIsNone(data["mirrorCoolingUntil"])
        self.assertEqual(data["runningSources"], {"official": 0, "mirror": 0, "pool": 1})
        self.assertEqual(data["activity"]["nextQueuedAt"], self.now.isoformat())
        jobs = {row["target"]: row for row in data["jobs"]}
        self.assertEqual(jobs["26"]["requestSource"], "pool")
        self.assertEqual(data["currentWork"]["pool"]["id"], jobs["26"]["id"])
        self.assertEqual(jobs["26"]["provider"], "fxembed")
        self.assertEqual(jobs["26"]["runAfter"], until)
        self.assertEqual(jobs["27"]["requestSource"], "official")
        self.assertNotIn("SECRET", str(data))

        self.db.execute("UPDATE jobs SET state='ready', lease_until=NULL, lease_owner=NULL")
        self.db.execute("UPDATE provider_cooldowns SET retry_at=now()-interval '1 second'")
        data = self.dashboard()
        self.assertEqual(data["runningSources"]["pool"], 0)
        self.assertTrue(all(job["requestSource"] == "official" for job in data["jobs"]))
        self.assertIsNone(data["poolCoolingUntil"])
        enabled.return_value = False
        self.assertFalse(self.dashboard()["poolEnabled"])

    def test_unconfirmed_profile_can_resume_with_an_anchor_before_first_page(self):
        self.db.execute(
            "INSERT INTO targets(handle,source,state) VALUES ('sample','fxembed','paused')"
        )
        queue(self.db, "timeline", "sample", {"source": "fxembed", "handle": "sample"})
        self.db.execute(
            "UPDATE jobs SET state='paused',last_error_code='profile_unconfirmed'"
        )
        result = self.client.post(
            "/api/crawl", json={"text": "@sample", "anchorPostId": "321"}
        )
        self.assertEqual(result.status_code, 202)
        self.assertEqual(result.get_json()["queued"], 1)
        self.assertEqual(self.dashboard()["activity"]["queued"], 1)
        jobs = self.db.execute(
            "SELECT payload->>'anchorPostId' AS anchor FROM jobs"
        ).fetchall()
        self.assertEqual(jobs, [{"anchor": "321"}])

    def test_empty_or_only_running_has_no_pending_schedule(self):
        empty = {
            "running": 0,
            "queued": 0,
            "retrying": 0,
            "nextRetryAt": None,
            "nextQueuedAt": None,
        }
        self.assertEqual(self.dashboard()["activity"], empty)
        self.status("11")
        self.db.execute("UPDATE jobs SET attempts=1,last_error_code='http_500'")
        claim(self.db, lane="source")
        self.assertEqual(self.dashboard()["activity"], {**empty, "running": 1})

    def test_activity_is_global_and_excludes_hidden_and_unrelated_jobs(self):
        self.status("11")
        claim(self.db, lane="source")
        for key in ("12", "13", "14", "15", "16"):
            self.status(key)
        self.db.execute("INSERT INTO exclusions(post_id) VALUES ('16')")
        queue(self.db, "download", "file", {})
        self.db.execute("UPDATE jobs SET state='succeeded' WHERE dedupe_key='14'")
        self.db.execute("UPDATE jobs SET state='paused' WHERE dedupe_key='15'")
        self.db.execute(
            """UPDATE jobs SET last_error_code='http_500',attempts=1,
               run_after=now()+interval '1 hour' WHERE dedupe_key='12'"""
        )
        # A reset job may still have an old error but no attempts this run.
        self.db.execute(
            """UPDATE jobs SET last_error_code='http_500',run_after=now()-interval '1 hour'
               WHERE dedupe_key='13'"""
        )
        for i in range(PAGE_SIZE):
            self.status(str(100 + i))
        expected = {
            "running": 1,
            "queued": PAGE_SIZE + 1,
            "retrying": 1,
            "nextRetryAt": (self.now + timedelta(hours=1)).isoformat(),
            "nextQueuedAt": (self.now - timedelta(hours=1)).isoformat(),
        }
        for params in (
            {"page": 2},
            {"filter": "done"},
            {"filter": "retry"},
            {"filter": "active"},
        ):
            with self.subTest(params=params):
                data = self.dashboard(**params)
                self.assertEqual(data["activity"], expected)
                self.assertEqual(data["counts"]["all"], PAGE_SIZE + 5)
                if params.get("filter") == "retry":
                    self.assertEqual([job["target"] for job in data["jobs"]], ["12"])

    @patch("worker.crawl.pool_client.enabled", return_value=True)
    def test_checkpoint_wait_is_normal_continuation_and_shows_the_ticket_deadline(self, _):
        deadline = self.now + timedelta(seconds=2)
        queue(self.db, "status", "21", {"source": "fxembed", "id": "21", "pool": {
            "next": "p1." + "k"*65, "holdUntil": int(self.now.timestamp())+60,
            "ranking": "likes", "post": "21", "retryAt": deadline.timestamp(), "pages": 25,
        }})
        self.db.execute("""UPDATE jobs SET last_error_code='page_budget',
                          run_after=now()+interval '1 second' WHERE dedupe_key='21'""")
        data = self.dashboard(filter="queued")
        row = data["jobs"][0]
        self.assertEqual(row["queueStage"], "continue")
        self.assertFalse(row["autoRetry"])
        self.assertEqual(row["runAfter"], deadline.isoformat())
        self.assertEqual(data["activity"]["nextQueuedAt"], deadline.isoformat())

    def test_next_times_match_provider_route_and_page_specific_scheduling(self):
        for key in ("first", "next"):
            queue(
                self.db,
                "timeline",
                key,
                {
                    "source": "fxembed",
                    "scope": key,
                    "handle": key,
                    "profileRoute": "replies",
                },
            )
        self.db.execute(
            """INSERT INTO source_progress(scope,state,cursor) VALUES ('next:fxembed','partial','c')"""
        )
        self.db.execute(
            """UPDATE jobs SET attempts=1,last_error_code='http_500' WHERE dedupe_key='next'"""
        )
        self.db.execute(
            """INSERT INTO provider_cooldowns(provider,retry_at) VALUES
               ('fxembed',now()+interval '2 hours')"""
        )
        self.db.execute(
            """INSERT INTO timeline_health(source,route,pagination,retry_at) VALUES
               ('official','replies',false,now()+interval '1 hour'),
               ('official','replies',true,now()+interval '3 hours'),
               ('mirror','replies',true,now()+interval '4 hours'),
               ('official','media',false,now()+interval '5 hours')"""
        )
        data = self.dashboard()
        times = {job["target"]: job["runAfter"] for job in data["jobs"]}
        self.assertEqual(times["first"], (self.now + timedelta(hours=2)).isoformat())
        self.assertEqual(times["next"], (self.now + timedelta(hours=3)).isoformat())
        self.assertEqual(data["activity"]["nextQueuedAt"], times["first"])
        self.assertEqual(data["activity"]["nextRetryAt"], times["next"])
        self.db.execute("UPDATE jobs SET run_after=now()+interval '6 hours'")
        self.assertEqual(
            self.dashboard()["activity"]["nextRetryAt"],
            (self.now + timedelta(hours=6)).isoformat(),
        )
