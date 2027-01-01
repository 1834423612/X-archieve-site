"""Real PostgreSQL leases, synthetic upstream. No credentials or external requests."""

from contextlib import nullcontext
from unittest import TestCase
from unittest.mock import patch

from test_source_manager import replica
from test_timeline_archive import row

from worker import jobs, provider_limit, public_sources, sources
from worker import source_registry as registry
from worker.database import connect
from worker.ingest import queue


class SourceClaims(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.enterContext(patch.dict("os.environ", {
            "FXEMBED_SECONDARY_ORIGIN": "", "FXEMBED_MIRROR_ENABLED": "1",
            "FXEMBED_PROFILE_ORIGIN": "", "FXEMBED_POOL_ORIGIN": "",
        }))
        self.enterContext(patch.object(sources, "_pause_until", {}))
        self.network = self.enterContext(patch.object(sources, "_request_json"))
        self.enterContext(patch.object(sources, "pace"))

    def use(self, *sources):
        settings = registry.validate({"version": 1, "sources": list(sources)})
        self.enterContext(patch.object(registry, "installed", return_value=settings))
        return settings

    def add(self, handle="folio", uid="87", **extra):
        self.db.execute(
            "INSERT INTO targets(handle,user_id,state,source) VALUES (%s,%s,'syncing','fxembed')",
            (handle, uid),
        )
        queue(self.db, "timeline", handle, {"handle": handle, "scope": handle, "source": "fxembed", **extra})

    def test_each_replica_trips_only_its_own_route_and_pagination_and_reserves_a_probe(self):
        from worker import route_health, source_manager
        from worker.crawl import dashboard
        from worker.media import UpstreamError

        readers = self.use(replica("east"), replica("west"), {"id": "official", "enabled": False})
        east, west = readers["east"], readers["west"]
        with (patch.object(route_health, "connect", return_value=nullcontext(self.db)),
              route_health.monitor(), source_manager.select(east.provider)):
            for person in ("94", "95", "96"):
                with self.assertRaises(UpstreamError), route_health.watch(False, "media", True, person):
                    raise UpstreamError(500)
            with self.assertRaises(route_health.Cooling), route_health.watch(False, "media", True, "97"):
                self.fail("opened before deadline")
            with route_health.watch(False, "media", False, "97"):
                pass
            with source_manager.select(west.provider), route_health.watch(False, "media", True, "97"):
                pass
        affected = self.db.execute("SELECT source FROM timeline_health").fetchall()
        self.assertEqual(affected, [{"source": east.series}])
        self.assertRegex(east.series, r"^node_[0-9a-f]{12}$")
        for name, uid, node in (("f01", "87", east), ("f02", "88", east), ("f03", "89", west)):
            self.add(name, uid, anchorUserId=uid, profileRoute="media", readerIssuer=node.issuer)
            self.db.execute("""INSERT INTO source_progress(scope,state,cursor,provider,mode,target,endpoint,pages)
                 VALUES (%s,'in_progress','opaque','fxembed','timeline',%s,'fxembed-v2-profile-media',1)""",
                 (name + ":fxembed", name))
        first = jobs.claim(self.db, lane="source", source_slots=5)
        self.assertEqual([j["_provider"] for j in first], [west.provider])
        data = dashboard(self.db, {}, private=[])
        self.assertEqual(data["runningSources"][west.series], 1)
        self.assertEqual(data["runningSources"]["official"], 0)
        self.assertEqual(data["currentWork"][west.series]["id"], str(first[0]["job_id"]))
        self.assertEqual(data["breakdown"]["queuedCooling"], 2)
        self.assertEqual(data["routeCooldowns"][0]["source"], east.series)
        self.assertEqual(list(sorted(data["peerSources"])), sorted((east.series, west.series)))
        self.assertNotIn("fxembed_node:", str(data))
        self.assertNotIn("east.example.org", str(data))
        self.assertNotIn("opaque", str(data))
        self.db.execute("UPDATE timeline_health SET retry_at=now()-interval '1 second'")
        resumed = jobs.claim(self.db, lane="source", source_slots=4)
        self.assertEqual([j["_provider"] for j in resumed], [east.provider])
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        with (patch.object(route_health, "connect", return_value=nullcontext(self.db)),
              route_health.monitor(), source_manager.select(east.provider),
              route_health.watch(False, "media", True, "97")):
            pass
        self.assertEqual(jobs.claim(self.db, lane="source")["_provider"], east.provider)

    def test_late_shared_wait_is_scoped_to_its_node_even_with_no_pool_or_legacy_mirror(self):
        self.use(replica("north", operations=["statuses"]))
        self.add(anchorUserId="87", profileRoute="statuses")
        current = jobs.claim(self.db, lane="source")
        issuer = current["_provider"]
        until = self.db.execute("""INSERT INTO provider_cooldowns VALUES (%s,now()+interval '5 minutes')
                                    RETURNING retry_at""", (issuer,)).fetchone()["retry_at"]
        # A durable hold can arrive after picking the current reader.
        jobs.handle_failure(self.db, current, provider_limit.Waiting(until, issuer))
        other = jobs.claim(self.db, lane="source")
        self.assertIsNotNone(other)
        self.assertNotEqual(other["_provider"], issuer)
        self.assertEqual(other["job_id"], current["job_id"])
        self.assertEqual(other["attempts"], current["attempts"])
        self.network.assert_not_called()

    def test_circuit_can_close_between_claim_and_unpinned_head_without_delaying_other_readers(self):
        from worker import route_health
        for ready in (True, False):
            with self.subTest(alternate=ready), self.db.transaction(force_rollback=True):
                self.use(replica("north", operations=["statuses"]))
                self.add(anchorUserId="87")
                self.db.execute("""UPDATE targets SET capture_policy=capture_policy||'{"reply":false}'""")
                current = jobs.claim(self.db, lane="source")
                issuer = current["_provider"]
                for name in (issuer,) if ready else registry.public_labels():
                    if name in ("fxembed", "fxembed_node:north"):
                        until = self.db.execute("""INSERT INTO timeline_health(source,route,pagination,retry_at)
                            VALUES (%s,'statuses',false,now()+interval '5 minutes') RETURNING retry_at""",
                            (registry.public_labels()[name],)).fetchone()["retry_at"]
                jobs.handle_failure(self.db, current, route_health.Cooling(until))
                other = jobs.claim(self.db, lane="source")
                if ready:
                    self.assertIsNotNone(other)
                    self.assertNotEqual(other["_provider"], issuer)
                    self.assertEqual(other["job_id"], current["job_id"])
                    self.assertEqual(other["attempts"], current["attempts"])
                else:
                    self.assertIsNone(other)
                    self.assertEqual(self.db.execute("SELECT run_after FROM jobs WHERE job_id=%s",
                                                     (current["job_id"],)).fetchone()["run_after"], until)
                self.network.assert_not_called()

    def test_named_head_route_cooling_is_consistent_for_manual_and_background_reads(self):
        from worker import route_health, source_manager

        settings = self.use(replica("east"), replica("west"), {"id": "official", "enabled": False})
        east, west = settings["east"], settings["west"]
        with (patch.object(route_health, "connect", return_value=nullcontext(self.db)),
              route_health.monitor(), source_manager.select(east.provider)):
            for person in ("94", "95", "96"):
                with self.assertRaises(TimeoutError), route_health.watch(False, "statuses", False, person):
                    raise TimeoutError()
        self.assertEqual(public_sources.available(self.db, "statuses"), [west.provider])
        self.assertCountEqual(public_sources.available(self.db, "media"), [east.provider, west.provider])
        self.add(anchorUserId="87", profileRoute="statuses")
        self.assertEqual(jobs.claim(self.db, lane="source")["_provider"], west.provider)

    def test_public_performance_keeps_peers_distinct_and_safe_after_config_changes(self):
        from unittest.mock import Mock

        from worker import queue_metrics

        settings = self.use(replica("east"), replica("west"))
        self.add(anchorUserId="87", profileRoute="media")
        work = jobs.claim(self.db, lane="source")
        with (patch.object(queue_metrics, "connect", return_value=nullcontext(self.db)),
              patch.object(queue_metrics, "_pending", queue_metrics.buffer())):
            with queue_metrics.track(work):
                for reader, status in (("east", 500), ("west", 200), ("west", 200)):
                    attempt = Mock(provider=settings[reader].provider, status=status, delay=None)
                    queue_metrics.dispatched(attempt, "https://example.org/2/profile/id:87/media", {})
                    queue_metrics.finished(attempt, status == 200)
            queue_metrics.flush(force=True)
        self.use(replica("west", origin="https://other.example.org"))
        records = [{"id": str(work["job_id"])}]
        data = queue_metrics.dashboard(self.db, records)
        for stats in (data, records[0]["requestStats"]):
            self.assertEqual((stats["requests"], stats["failed"]), (3, 1))
            self.assertEqual(stats["sources"]["mirror"]["requests"], 0)
            self.assertEqual(stats["sources"][settings["east"].series]["failed"], 1)
            self.assertEqual(stats["sources"][settings["west"].series]["succeeded"], 2)
            for secret in ("east", "west", "example.org", "fxembed_node:", settings["east"].issuer):
                self.assertNotIn(secret, str(stats))

    def test_named_reader_is_visible_during_cooldown_only_for_matching_public_jobs(self):
        self.use(replica("north", operations=["media"]), replica("east", operations=["media"]))
        self.add(anchorUserId="87", profileRoute="media")
        self.add("hidden", "88", profileRoute="media", privateUid="88")
        self.add("part", "89", profileRoute="articles")
        self.add("later", "90", profileRoute="media")
        self.db.execute("UPDATE jobs SET run_after=now()+interval '1 hour' WHERE payload->>'handle'='later'")
        self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed',now()+interval '5 minutes')")
        choices = self.db.execute(public_sources.ready_alternatives()).fetchall()
        self.assertEqual(len(choices), 1)
        self.assertIn(choices[0]["provider"], {registry.NODE + "north", registry.NODE + "east"})
        job = jobs.claim(self.db, lane="source")
        self.assertEqual(job["payload"]["handle"], "folio")
        self.assertEqual(job["job_id"], choices[0]["job_id"])
        self.assertFalse(self.db.execute(public_sources.ready_alternatives()).fetchall())

    def test_no_conversation_reader_or_pool_only_soft_wait_is_not_open(self):
        from psycopg import sql

        from worker import public_recovery

        def open_for_work():
            return self.db.execute(sql.SQL("SELECT {} IS NULL AS free").format(
                public_recovery.conversation_wait(),
            )).fetchone()["free"]

        self.use({"id": "official", "enabled": False})
        self.assertFalse(open_for_work())
        with patch("worker.pool_client.enabled", return_value=True):
            self.assertTrue(open_for_work())
            self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed_pool:pace:conversation',now()+interval '1 minute')")
            self.assertFalse(open_for_work())
            self.use({"id": "official", "enabled": False}, replica("north", operations=["conversation"]))
            self.assertTrue(open_for_work())

    def test_preview_many_failed_nodes_has_a_single_bounded_budget(self):
        settings = self.use(*[replica(f"node{i}") for i in range(16)])
        attempts = []

        def read(provider):
            from worker import source_manager
            attempts.append(source_manager.primary().id)
            raise ConnectionResetError()

        with self.assertRaises(ConnectionResetError):
            public_sources.read_head([n.provider for n in settings.values() if n.peer], read)
        self.assertEqual(len(set(attempts)), 3)
        self.assertEqual(len(attempts), 3)

    def test_pool_filter_before_lease_and_in_dashboard_and_release_disabled_ticket(self):
        self.use({"id": "pool", "operations": ["profile"]})
        self.add(anchorUserId="87", profileRoute="media", pool={
            "uid": "87", "route": "media", "next": "p1." + "a"*70, "holdUntil": 4000000000,
        })
        with patch("worker.pool_client.enabled", return_value=True):
            self.assertIsNone(jobs.claim(self.db, lane="pool"))
            self.assertFalse(self.db.execute(public_sources.ready_alternatives()).fetchall())
            self.assertIsNotNone(jobs.claim(self.db, lane="source"))

    def test_no_enabled_reader_for_a_route_does_not_burn_an_attempt(self):
        self.use({"id": "official", "operations": ["profile"]}, replica("north", operations=["articles"]))
        self.add(anchorUserId="87", profileRoute="replies")
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.assertEqual(self.db.execute("SELECT attempts,state FROM jobs").fetchone(),
                         {"attempts": 0, "state": "ready"})
        with self.assertRaises(sources.SourceError):
            public_sources.available(self.db, "replies")

    def test_disabled_and_cooling_previews_are_optional(self):
        from worker import capture_plan, route_health

        self.use({"id": "official", "enabled": False})
        self.assertEqual(capture_plan.preview_readers(self.db, "handle", "folio"), ())
        with patch.object(public_sources, "available", side_effect=route_health.Cooling(None)):
            self.assertEqual(capture_plan.preview_readers(self.db, "handle", "folio"), ())
        with patch.object(public_sources, "read_head", side_effect=route_health.Cooling(None)):
            self.assertIsNone(capture_plan.preview("handle", "folio", [registry.OFFICIAL]))
        self.network.assert_not_called()

    def test_previews_and_manual_heads_share_busy_reader_state(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        from worker import capture_plan, public_once, source_manager

        settings = self.use({"id": "official", "enabled": False}, replica("north"), replica("south"))
        self.enterContext(patch.object(source_manager, "_gates", {}))
        self.enterContext(patch.object(public_sources, "_turn", iter([0, 0])))
        self.enterContext(patch.object(public_once, "connect", return_value=nullcontext(self.db)))
        self.add()
        arrived, finish = Event(), Event()

        def hold():
            arrived.set()
            return finish.wait(10)

        seen = []

        def lookup(*args, **kwargs):
            seen.append(source_manager.primary().id)
            return {"id": "87", "screen_name": "folio", "name": "Folio"}

        with (ThreadPoolExecutor(1) as workers,
              patch.object(sources, "public_profile", side_effect=lookup),
              patch.object(sources, "check_bound_profile", side_effect=lookup)):
            running = workers.submit(source_manager.run, settings["north"], "media", hold, scope="public")
            try:
                self.assertTrue(arrived.wait(2))
                readers = capture_plan.preview_readers(self.db, "handle", "folio")
                self.assertEqual(capture_plan.preview("handle", "folio", readers)["name"], "Folio")
                self.assertEqual(public_once.execute("folio", "profile")["saved"], 1)
                self.assertEqual(seen, ["south", "south"])
                self.assertIsNone(capture_plan.preview("handle", "folio", [settings["north"].provider]))
                self.assertEqual(seen, ["south", "south"])
            finally:
                finish.set()
            self.assertTrue(running.result(2))

    def test_optional_profile_saturation_never_delays_a_different_listing(self):
        from worker import source_manager

        self.use({"id": "official", "enabled": False}, replica("lookup", operations=["profile"]),
                 replica("lists", operations=["replies"]))
        self.add(userId="87", refreshProfile=True)
        self.network.return_value = {"results": [row("99")]}
        actual = source_manager.score

        def score(node, operation):
            return (True, False, 1, 0) if node.id == "lookup" else actual(node, operation)

        with (patch.object(source_manager, "score", side_effect=score),
              patch.object(sources, "refresh_profile", return_value=None) as read):
            jobs.process(self.db, jobs.claim(self.db, lane="source"))
            read.assert_not_called()
        self.assertEqual([c.args[0] for c in self.network.call_args_list],
                         ["https://lists.example.org/2/profile/id:87/statuses"])

    def test_head_ranking_is_route_specific_and_never_expands_the_shortlist(self):
        from worker import source_manager

        settings = self.use(replica("north"), replica("south"), replica("other", operations=["articles"]))
        self.enterContext(patch.object(source_manager, "_gates", {}))
        self.enterContext(patch.object(public_sources, "_turn", iter([0, 0])))
        north, south = settings["north"], settings["south"]
        for _ in range(3):
            source_manager.run(north, "profile", lambda: {"code": 503}, scope="public")
        candidates = (north.provider, south.provider)
        self.assertEqual(public_sources.head_order(candidates, "profile"), candidates[::-1])
        self.assertEqual(public_sources.head_order(candidates, "status"), candidates)
        self.assertEqual(public_sources.head_order([north.provider], "profile"), (north.provider,))
        for name in ("private", "private_x", "twitterapi", "other"):
            with self.subTest(name=name):
                with self.assertRaisesRegex(sources.SourceError, "No source"):
                    public_sources.read_head([settings[name].provider], self.fail)
        self.network.assert_not_called()

    def test_periodic_profile_and_list_are_dispatched_separately_at_most_once(self):
        self.use({"id": "official", "enabled": False}, replica("lookup", operations=["profile"]),
                 replica("lists", operations=["replies"]))
        self.add(userId="87", refreshProfile=True)
        self.network.side_effect = [
            {"user": {"id": "87", "screen_name": "folio", "statuses": 15}},
            {"results": [row("99")]},
        ]
        jobs.process(self.db, jobs.claim(self.db, lane="source"))
        self.assertEqual([c.args[0] for c in self.network.call_args_list], [
            "https://lookup.example.org/2/profile/id:87", "https://lists.example.org/2/profile/id:87/statuses",
        ])

    def test_cooling_metadata_does_not_stop_a_permitted_listing(self):
        self.use({"id": "official", "operations": ["profile"]}, replica("lists", operations=["replies"]))
        self.add(userId="87", refreshProfile=True)
        self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed',now()+interval '5 minutes')")
        self.network.return_value = {"results": [row("99")]}
        jobs.process(self.db, jobs.claim(self.db, lane="source"))
        self.assertEqual([c.args[0] for c in self.network.call_args_list],
                         ["https://lists.example.org/2/profile/id:87/statuses"])

    def test_paid_routes_follow_the_real_endpoints_even_when_public_operations_are_split(self):
        self.use({"id": "official", "operations": ["profile"]}, {"id": "twitterapi", "operations": ["status"]})
        queue(self.db, "status", "single", {"source": "twitterapi", "id": "98"})
        self.assertEqual(jobs.claim(self.db, lane="source")["dedupe_key"], "single")
        queue(self.db, "timeline", "lookup", {"source": "twitterapi", "handle": "later"})
        self.use({"id": "twitterapi", "operations": ["profile"]})
        self.assertIsNone(jobs.claim(self.db, lane="source"))

    def test_paid_fallback_cannot_switch_off_a_denied_source_configuration(self):
        self.use({"id": "twitterapi", "enabled": False})
        self.add(uid=None)
        self.db.execute("UPDATE jobs SET attempts=1")
        job = jobs.claim(self.db, lane="source")
        with patch.dict("os.environ", TWITTERAPI_IO_KEY="mock", ARCHIVE_ENABLE_PAID_FALLBACK="1"):
            jobs.handle_failure(self.db, job, sources.UpstreamError(500))
        self.assertEqual(self.db.execute("SELECT payload->>'source' AS name FROM jobs").fetchone()["name"], "fxembed")

    def test_source_batch_spreads_compatible_heads_without_moving_a_cursor_or_a_cooldown(self):
        self.use({"id": "official", "enabled": False}, replica("north", workers=4),
                 replica("south", workers=4), replica("cold"), replica("other", operations=["status"]))
        self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed_node:cold',now()+interval '5 minutes')")
        for i in range(8):
            self.add("account" + str(i), str(90 + i), profileRoute="replies")
        self.add("pinned", "1234", profileRoute="statuses", readerIssuer=registry.source("north").issuer)
        self.db.execute("""INSERT INTO source_progress(scope, state, cursor, pages)
                           VALUES ('pinned:fxembed','in_progress','opaque',1)""")
        batch = jobs.claim(self.db, lane="source", source_slots=8)
        self.assertEqual(len(batch), 8)
        self.assertCountEqual([j["_provider"] for j in batch], ["fxembed_node:north", "fxembed_node:south"] * 4)
        self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed_node:north',now()+interval '5 minutes')")
        self.assertFalse(jobs.claim(self.db, lane="source", source_slots=4))
        self.db.execute("DELETE FROM provider_cooldowns")
        [last] = jobs.claim(self.db, lane="source", source_slots=4)
        self.assertEqual(last["_provider"], "fxembed_node:north")

    def test_full_replica_supports_initial_read_and_issuer_bound_timeline(self):
        self.use({"id": "official", "enabled": False}, replica("north"))
        self.add(uid=None)
        self.network.side_effect = [
            {"user": {"id": "87", "screen_name": "folio", "statuses": 15}},
            {"results": [row("100")], "cursor": {"bottom": "private-to-north"}},
            {"results": [row("99")]},
        ]
        first = jobs.claim(self.db, lane="source")
        jobs.process(self.db, first)
        self.assertEqual([c.args[0] for c in self.network.call_args_list], [
            "https://north.example.org/2/profile/folio", "https://north.example.org/2/profile/id:87/statuses",
        ])
        self.use(replica("west"), replica("north"))
        self.db.execute("UPDATE jobs SET run_after=now()")
        second = jobs.claim(self.db, lane="source")
        jobs.process(self.db, second)
        self.assertEqual(self.network.call_args.args[0], "https://north.example.org/2/profile/id:87/statuses")
        self.assertEqual(self.network.call_args.args[1].get("cursor"), "private-to-north")
        self.assertEqual(self.db.execute("SELECT count(*) n FROM posts").fetchone()["n"], 2)

    def test_healthy_walk_crosses_multiple_page_quanta_without_refetch_or_cooldown(self):
        self.enterContext(patch.dict("os.environ", {"ARCHIVE_PAGE_INTERVAL": "1", "ARCHIVE_PAGES_PER_RUN": "25"}))
        self.use({"id": "official", "enabled": False}, replica("north", rpm=120))
        self.add(uid=None)
        total = 53
        self.network.side_effect = [
            {"user": {"id": "87", "screen_name": "folio", "statuses": total}},
            *[{"results": [row(str(1000 - i))], "cursor": {"bottom": f"page-{i + 1}"}}
              for i in range(total - 1)],
            {"results": [row(str(1001 - total))]},
            {"results": []},  # The independent media sweep must get a clean head.
        ]
        turns = []
        for i in range(total + 1):
            job = jobs.claim(self.db, lane="source")
            self.assertIsNotNone(job, i)
            self.assertEqual(job["dedupe_key"], "folio", i)
            jobs.process(self.db, job)
            after = self.db.execute(
                """SELECT state,attempts,lease_owner,last_error_code,EXTRACT(epoch FROM run_after-now()) AS delay
                     FROM jobs WHERE job_id=%s""", (job["job_id"],),
            ).fetchone()
            self.assertIsNone(after["lease_owner"])
            if i == total:
                self.assertEqual(after["state"], "succeeded", after)
                break
            self.assertEqual((after["state"], after["attempts"], after["delay"]), ("ready", 0, 1), after)
            if after["last_error_code"]:
                self.assertEqual(after["last_error_code"], "page_budget")
                turns.append(i + 1)
            # Advance the due time of this row only after verifying its actual delay.
            self.db.execute("UPDATE jobs SET run_after=now() WHERE job_id=%s", (job["job_id"],))
        self.assertEqual(turns, [25, 50])
        self.assertEqual(self.network.call_count, total + 2)
        self.assertTrue(self.network.call_args.args[0].endswith("/media"))
        self.assertFalse(self.network.call_args.args[1].get("cursor"))
        self.assertEqual([c.args[1].get("cursor") for c in self.network.call_args_list[1:-1]],
                         [None, *[f"page-{i}" for i in range(1, total)]])
        self.assertEqual(self.db.execute("SELECT count(*) n FROM posts").fetchone()["n"], total)

    def test_name_lookup_can_yield_to_a_different_reader_without_retrying_profile(self):
        self.use({"id": "official", "enabled": False}, replica("lookup", operations=["profile"]),
                 replica("lists", operations=["replies"]))
        self.add(uid=None, userId=None)
        self.db.execute("UPDATE jobs SET priority=%s", (jobs.FIRST_CAPTURE,))
        self.network.side_effect = [
            {"user": {"id": "87", "screen_name": "folio", "statuses": 15}},
            {"results": [row("100")]},
        ]
        jobs.process(self.db, jobs.claim(self.db, lane="source"))
        self.assertEqual(self.network.call_count, 1)
        job = self.db.execute("""SELECT state,priority,attempts,run_after<=now() AS due,
                                       payload->>'anchorUserId' AS uid FROM jobs WHERE dedupe_key='folio'""").fetchone()
        self.assertEqual(job, {"state": "ready", "priority": jobs.FIRST_CAPTURE, "attempts": 0,
                               "due": True, "uid": "87"})
        jobs.process(self.db, jobs.claim(self.db, lane="source"))
        self.assertEqual([c.args[0] for c in self.network.call_args_list], [
            "https://lookup.example.org/2/profile/folio", "https://lists.example.org/2/profile/id:87/statuses",
        ])
        self.assertTrue(self.network.call_args.args[1].get("with_replies") == "true")
        self.assertEqual(self.db.execute("SELECT state FROM jobs WHERE dedupe_key='folio'").fetchone()["state"],
                         "succeeded")

    def test_unconfigured_supplements_do_not_leave_unclaimable_jobs(self):
        self.use({"id": "official", "operations": ["replies"]})
        self.add(anchorUserId="87", profileRoute="replies")
        job = jobs.claim(self.db, lane="source")
        jobs.schedule_sweeps(self.db, job, job["payload"])
        self.assertFalse(self.db.execute("SELECT FROM jobs WHERE payload ? 'recoveryRoute'").fetchall())

    def test_media_reader_in_cooldown_is_still_scheduled(self):
        self.use({"id": "official", "operations": ["replies"]}, replica("images", operations=["media"]))
        self.add(anchorUserId="87", profileRoute="replies")
        self.db.execute("""INSERT INTO provider_cooldowns(provider,retry_at)
                            VALUES ('fxembed_node:images',now()+interval '2 minutes')""")
        self.network.return_value = {"results": [row("123")]}
        jobs.process(self.db, jobs.claim(self.db, lane="source"))
        self.assertEqual(self.db.execute("""SELECT state,payload->>'profileRoute' AS route
                                              FROM jobs WHERE dedupe_key='folio'""").fetchone(),
                         {"state": "ready", "route": "media"})
        self.db.execute("UPDATE jobs SET run_after=now()")
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.db.execute("DELETE FROM provider_cooldowns WHERE provider='fxembed_node:images'")
        self.network.return_value = {"results": []}
        jobs.process(self.db, jobs.claim(self.db, lane="source"))
        self.assertEqual(self.network.call_args.args[0], "https://images.example.org/2/profile/id:87/media")
        self.assertIsNone(self.network.call_args.args[1].get("cursor"))

    def test_disabled_peer_falls_back_to_a_fresh_head_without_poisoning_page_history(self):
        self.use({"id": "official", "enabled": False}, replica("north"))
        self.add(anchorUserId="87", profileRoute="statuses")
        self.network.return_value = {"results": [row("100")], "cursor": {"bottom": "own-token"}}
        jobs.process(self.db, jobs.claim(self.db, lane="source"))
        self.use()
        self.db.execute("UPDATE jobs SET run_after=now()")
        self.network.return_value = {"results": [row("100")], "cursor": {"bottom": "official"}}
        jobs.process(self.db, jobs.claim(self.db, lane="source"))
        self.assertIsNone(self.network.call_args.args[1].get("cursor"))
        self.assertEqual(self.db.execute("SELECT cursor,pages FROM source_progress").fetchone(),
                         {"cursor": "official", "pages": 1})
        self.db.execute("UPDATE jobs SET run_after=now()")
        self.network.return_value = {"results": [row("99")]}
        jobs.process(self.db, jobs.claim(self.db, lane="source"))
        self.assertEqual(self.network.call_args.args[1].get("cursor"), "official")
        self.assertEqual(self.db.execute("SELECT count(*) n FROM posts").fetchone()["n"], 2)

    def test_hot_issuer_stays_pinned_until_it_reopens_even_if_other_nodes_idle(self):
        self.use({"id": "official", "enabled": False}, replica("north"))
        self.add(anchorUserId="87", profileRoute="statuses")
        self.network.return_value = {"results": [row("100")], "cursor": {"bottom": "own-token"}}
        jobs.process(self.db, jobs.claim(self.db, lane="source"))
        self.use(replica("north"), replica("south"))
        self.db.execute("UPDATE jobs SET run_after=now()")
        self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed_node:north',now()+interval '2 minutes')")
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.assertEqual(self.network.call_count, 1)
        self.db.execute("DELETE FROM provider_cooldowns")
        self.assertEqual(jobs.claim(self.db, lane="source")["_provider"], "fxembed_node:north")

    def test_anonymous_handoff_is_symmetric_single_use_and_never_ignores_a_real_wait(self):
        from worker.media import UpstreamError
        for provider in ("fxembed", "fxembed_node:north"):
            for case in ("outage", "reset", "hold", "refusal", "cursor"):
                with self.subTest(provider=provider, case=case), self.db.transaction(force_rollback=True):
                    self.use(replica("north", operations=["statuses"]))
                    self.add(anchorUserId="87", profileRoute="statuses")
                    first = jobs.claim(self.db, lane="source")
                    first["_provider"] = provider
                    error = ConnectionResetError() if case == "reset" else UpstreamError(503, 45 if case == "hold" else 0)
                    if case == "refusal":
                        error.pool_blocked = True
                    if case == "cursor":
                        self.db.execute("""INSERT INTO source_progress(scope,cursor,state)
                            VALUES ('folio:fxembed','pinned','in_progress')""")
                    jobs.handle_failure(self.db, first, error)
                    second = jobs.claim(self.db, lane="source")
                    if case in ("outage", "reset"):
                        self.assertIsNotNone(second)
                        self.assertEqual({provider, second["_provider"]}, {"fxembed", "fxembed_node:north"})
                        self.assertEqual(first["job_id"], second["job_id"])
                        jobs.handle_failure(self.db, second, UpstreamError(503))
                        # A media sweep is independent work, it must not mask a
                        # second handoff of the failed listing in either direction.
                        self.db.execute("""UPDATE jobs SET run_after=now()+interval '1 hour'
                                           WHERE starts_with(dedupe_key,'folio:sweep:')""")
                        self.assertIsNone(jobs.claim(self.db, lane="source"))
                        self.assertTrue(self.db.execute("""SELECT run_after>now() AS held FROM jobs
                                           WHERE job_id=%s""", (first["job_id"],)).fetchone()["held"])
                    else:
                        self.assertIsNone(second)

    def test_held_named_reader_cannot_be_chosen_for_the_early_turn(self):
        self.use(replica("north"))
        self.add(anchorUserId="87", profileRoute="statuses")
        task = jobs.claim(self.db, lane="source")
        task["_provider"] = "fxembed"
        jobs.handle_failure(self.db, task, ConnectionResetError())
        self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed_node:north',now()+interval '1 minute')")
        self.assertIsNone(jobs.claim(self.db, lane="source"))

    def test_new_scheduling_never_duplicates_a_job_with_multiple_matching_replicas(self):
        self.use(*(replica("region" + str(i)) for i in range(12)))
        self.add(anchorUserId="87", profileRoute="statuses")
        self.assertEqual(jobs.claim(self.db, lane="source")["attempts"], 1)
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.assertEqual(self.db.execute("SELECT count(*) n FROM jobs").fetchone()["n"], 1)

    def test_disabled_issuer_never_sends_its_cursor_to_replacement_with_same_id(self):
        self.use({"id": "official", "enabled": False}, replica("north"))
        self.add(anchorUserId="87", profileRoute="statuses")
        self.network.return_value = {"results": [row("100")], "cursor": {"bottom": "own-token"}}
        jobs.process(self.db, jobs.claim(self.db, lane="source"))
        self.use({**replica("north"), "origin": "https://different.example.org"})
        self.db.execute("UPDATE jobs SET run_after=now()")
        replacement = jobs.claim(self.db, lane="source")
        self.assertIsNotNone(replacement)
        self.network.return_value = {"results": [row("100")]}
        jobs.process(self.db, replacement)
        self.assertIsNone(self.network.call_args.args[1].get("cursor"))
        self.assertTrue(self.network.call_args_list[0].args[0].startswith("https://north."))

    def test_direct_balancing_honors_node_only_wait_and_never_forwards_the_old_cookie(self):
        self.use({"id": "official", "enabled": False}, replica("north"), replica("south"))
        self.assertEqual(set(public_sources.providers("profile")), {"fxembed_node:north", "fxembed_node:south"})
        self.enterContext(patch.object(provider_limit, "connect", return_value=nullcontext(self.db)))
        self.enterContext(provider_limit.monitor())
        def response(endpoint, params, headers, attempt):
            if endpoint.startswith("https://north."):
                attempt.headers(429, {"Retry-After": "123"})
                raise sources.UpstreamError(429, 123)
            attempt.headers(200, {})
            return {"user": {"id": "87", "screen_name": "folio"}}
        self.network.side_effect = response
        with self.assertRaises(sources.UpstreamError):
            public_sources.read_head(["fxembed_node:north"], lambda _: sources.public_profile("folio"))
        self.assertEqual(public_sources.available(self.db, "profile"), ["fxembed_node:south"])
        self.assertEqual(public_sources.read_head(["fxembed_node:south"],
                                                  lambda _: sources.refresh_profile("folio", None))["id"], "87")
        self.assertEqual([c.args[2] for c in self.network.call_args_list], [{}, {}])
        self.assertTrue(self.network.call_args.args[0].startswith("https://south."))
        self.add(anchorUserId="87", profileRoute="statuses")
        self.network.side_effect = None
        self.network.return_value = {"results": [row("100")]}
        jobs.process(self.db, jobs.claim(self.db, lane="source"))
        self.assertTrue(self.network.call_args.args[0].startswith("https://south."))

    def test_legacy_mirror_only_claims_its_enabled_operations(self):
        self.use({"id": "mirror", "operations": ["media"]})
        self.enterContext(patch.dict("os.environ", FXEMBED_SECONDARY_ORIGIN="https://mirror.example.org"))
        self.add(anchorUserId="87", profileRoute="statuses")
        self.assertIsNone(jobs.claim(self.db, lane="mirror"))
        self.db.execute("""UPDATE jobs SET payload=payload||'{"profileRoute":"media"}'""")
        self.assertIsNotNone(jobs.claim(self.db, lane="mirror"))
