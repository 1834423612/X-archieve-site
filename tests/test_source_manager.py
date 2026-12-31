"""Transport-independent admission, restricted routes and ownership on failure."""

import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from unittest import TestCase
from unittest.mock import Mock, patch

from worker import (
    pool_client,
    private_fx,
    private_routing,
    private_runs,
    sources,
)
from worker import source_manager as manager
from worker import source_registry as registry


def replica(name, **kw):
    return {"id": name, "origin": f"https://{name}.example.org", "driver": "fxembed", **kw}


class SourceManager(TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            "FXEMBED_MIRROR_ENABLED": "1", "FXEMBED_SECONDARY_ORIGIN": "",
            "FXEMBED_PROFILE_ORIGIN": "", "ARCHIVE_SOURCE_WORKERS": "6",
        }))
        self.enterContext(patch.object(manager, "_gates", {}))

    def install(self, *nodes):
        settings = registry.validate({"version": 1, "sources": list(nodes)})
        self.enterContext(patch.object(registry, "installed", return_value=settings))
        return settings

    def test_new_public_nodes_resolve_on_each_connection_and_pin_only_public_ips(self):
        import socket
        self.install(replica("north"))
        with sources.public_client():
            pool = sources._client.get().connection_from_url("https://north.example.org")
            connection = pool.ConnectionCls("north.example.org", port=443)
            with patch("socket.getaddrinfo") as resolve, patch("urllib3.util.connection.create_connection") as connect:
                def address(ip):
                    af = socket.AF_INET6 if ":" in ip else socket.AF_INET
                    return (af, socket.SOCK_STREAM, 6, "", (ip, 443))
                resolve.return_value = [address("93.184.216.34")]
                connection._new_conn()
                self.assertEqual(connect.call_args.args[0], ("93.184.216.34", 443))
                self.assertEqual(connection.host, "north.example.org")
                for unsafe in ("127.0.0.1", "100.64.1.1", "169.254.169.254", "::ffff:127.0.0.1",
                               "2002:7f00:0001::", "::", "224.0.0.1", "0.0.0.0", "64:ff9b::a00:1", "10.0.0.3"):
                    with self.subTest(unsafe=unsafe):
                        resolve.return_value = [address("93.184.216.34"), address(unsafe)]
                        with self.assertRaises(manager.SourceError):
                            connection._new_conn()
                        self.assertEqual(connection.host, "north.example.org")
                        self.assertEqual(connect.call_count, 1)
                resolve.return_value = [address("2606:4700:4700::1111")]
                connection._new_conn()
                self.assertEqual(connect.call_args.args[0], ("2606:4700:4700::1111", 443))

    def test_public_credentials_and_unlisted_endpoints_are_refused_before_pacing(self):
        self.install(replica("north", operations=["media"]))
        dispatch = self.enterContext(patch.object(sources, "_dispatch"))
        for endpoint, headers in (
            ("https://unlisted.example.org/2/status/5", {}),
            (sources.OFFICIAL + "/2/profile/name", {"Authorization": "test"}),
            (sources.OFFICIAL + "/2/profile/name", {"cookie": "test"}),
            (sources.OFFICIAL + "/2/profile/name", {"Host": "other"}),
            (sources.OFFICIAL + "/2/invalid/7", {}),
            (pool_client.ORIGIN + "/2/status/1", {"X-API-Key": "test"}),
            ("https://north.example.org/2/status/5", {}),
            ("https://north.example.org/2/profile/id:1/media", {"Authorization": "test"}),
        ):
            with self.subTest(endpoint=endpoint), self.assertRaises(sources.SourceError):
                sources.request_json(endpoint, {}, headers)
        dispatch.assert_not_called()
        sources.request_json("https://north.example.org/2/profile/id:1/media", {}, {})
        dispatch.assert_called_once()

    def test_public_manual_personal_and_automatic_personal_share_admission(self):
        self.install()
        call = self.enterContext(patch.object(manager, "run", wraps=manager.run))
        self.enterContext(patch.object(sources, "_dispatch", return_value={}))
        self.enterContext(patch.object(private_fx, "launch", return_value={"code": 200}))
        self.enterContext(patch.object(private_fx, "_exclusive"))
        self.enterContext(patch.object(private_fx, "_finish"))
        sources.request_json(sources.OFFICIAL + "/2/status/1", {}, {})
        payload = {"kind": "timeline", "target": "id:123"}
        args = (123, {}, "grant", payload)
        private_fx._read_once(lambda: (*args, 1))
        private_runs._request({"authorized_by": 9, "include_reposts": False, "listing": "profile_statuses"}, args)
        self.assertEqual([(c.args[0].id, c.args[1], c.kwargs["scope"]) for c in call.call_args_list],
                         [("official", "status", "public"), ("private", "replies", "personal"),
                          ("private", "statuses", "personal")])

    def test_restricted_source_skips_forbidden_routes_before_spending_personal_grant(self):
        self.install({"id": "private", "operations": ["profile", "media"]})
        self.assertEqual(private_routing.listings({}), ("media",))
        db = Mock()
        with self.assertRaises(private_fx.Refused):
            private_fx._charge(db, {}, {}, "grant", {"kind": "timeline", "target": "id:1"})
        db.execute.assert_not_called()
        with self.assertRaises(private_fx.Refused):
            private_routing.listings({"original": False, "reply": False, "repost": False, "article": True})
        network = Mock()
        for name, scope in (("private", "public"), ("official", "personal"), ("private_x", "public")):
            with self.assertRaises(sources.SourceError):
                manager.run(registry.source(name), "status", network, scope=scope)
        network.assert_not_called()

    def test_session_caps_govern_the_real_sql_windows(self):
        self.install({"id": "private", "rpm": 5, "hourly": 7, "daily": 11})
        db = Mock()
        db.execute.return_value.fetchone.return_value = {
            "latest": None, "pending": None, "minute": 0, "hourly": 0, "daily": 0,
            "minute_edge": None, "hourly_edge": None, "daily_edge": None, "pause": None,
            "locked": False, "provider": None, "n": None,
        }
        info = private_fx._budget(db, "personal")
        self.assertEqual(db.execute.call_args.args[1], (4, 6, 10, "personal"))
        self.assertEqual([info[k] for k in ("minuteLimit", "hourlyLimit", "limit", "interval")],
                         [5, 7, 11, 12])

    def test_registered_public_issuers_share_one_optional_handoff_without_broadening_access(self):
        north = self.install(replica("north"))["north"]
        error = sources.UpstreamError(503)
        with patch.object(sources, "_read_pool", return_value={"code": 200}) as read:
            for provider in (north.provider, registry.OFFICIAL, registry.MIRROR):
                error.provider = provider
                with sources.track_pool_attempts(lambda path: None):
                    self.assertEqual(sources._pool_page(error, "/2/status/77", {}), {"code": 200})
            for provider in (registry.POOL, "fxembed_node:missing", "private", "twitterapi", None):
                error.provider = provider
                self.assertIsNone(sources._pool_page(error, "/2/status/77", {}))
            error.provider = north.provider
            error.retry_after = 5
            self.assertIsNone(sources._pool_page(error, "/2/status/77", {}))
            self.assertEqual(read.call_count, 3)

    def test_busy_and_nested_observation_are_attributed_to_the_exact_reader(self):
        self.install(replica("north"), replica("west"))
        url = "https://north.example.org/2/status/81"
        with patch("threading.Condition.wait_for", return_value=False), self.assertRaises(sources.provider_limit.Waiting) as error:
            sources.request_json(url, {}, {})
        self.assertEqual(error.exception.provider, "fxembed_node:north")
        with (patch.object(sources, "_request_json", return_value={"code": 200}) as request,
              patch.object(sources, "pace"), sources._public_origin("https://west.example.org")):
            sources.request_json(url, {}, {})
        self.assertEqual(request.call_args.args[3].provider, "fxembed_node:north")

    def test_text_status_is_not_a_success_and_only_overload_cuts_capacity(self):
        node = self.install(replica("north", workers=6))["north"]
        for code in ("404", "403", "user", None, "429", "503", "500"):
            manager.run(node, "media", lambda code=code: {"code": code}, scope="public")
        info = manager.snapshot(node, "media")
        self.assertEqual((info["failures"], info["limit"]), (3, 3))

    def test_pin_public_dual_stack_without_reresolving_or_replaying_an_http_request(self):
        import socket

        conn = manager._PublicConnection("north.example.org", port=443, timeout=10)
        v4, v6 = "93.184.216.34", "2606:4700:4700::1111"
        answers = [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", (v6, 443)),
                   (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2606:4700:4700::1001", 443)),
                   (socket.AF_INET, socket.SOCK_STREAM, 6, "", (v4, 443))]
        with (patch("socket.getaddrinfo", return_value=answers) as resolve,
              patch("urllib3.util.connection.create_connection", side_effect=[OSError("ipv6 down"), object()]) as connect):
            conn._new_conn()
        self.assertEqual(resolve.call_count, 1)
        self.assertEqual([c.args[0][0] for c in connect.call_args_list], [v6, v4])
        self.assertEqual((conn.host, conn.timeout), ("north.example.org", 10))

    def test_bounded_capacity_and_exit_even_on_cancel(self):
        settings = self.install(replica("north"), replica("west"))
        nodes = [settings["north"], settings["west"]]
        arrived, finish = Event(), Event()
        def block():
            arrived.set()
            finish.wait(5)
            raise KeyboardInterrupt
        with ThreadPoolExecutor(2) as workers:
            task = workers.submit(manager.run, nodes[0], "media", block, scope="public")
            try:
                self.assertTrue(arrived.wait(2))
                self.assertEqual(manager.choose(nodes, "media"), nodes[1])
                with self.assertRaises(manager.Busy):
                    manager.run(nodes[0], "profile", self.fail, scope="public", timeout=0.01)
                self.assertEqual(manager.run(nodes[1], "media", lambda: 42, scope="public"), 42)
            finally:
                finish.set()
            with self.assertRaises(KeyboardInterrupt):
                task.result(2)
        self.assertEqual(manager.run(nodes[0], "media", lambda: 21, scope="public"), 21)
        self.assertEqual(manager.snapshot(nodes[0], "media")["active"], 0)

    def test_burst_admits_at_most_configured_slots_and_releases_after_interrupts(self):
        north = self.install(replica("north", workers=4))["north"]
        entered, release = Barrier(5), Event()

        def hold(cancel):
            entered.wait(timeout=10)
            if not release.wait(10):
                self.fail("Timed out waiting for test release")
            if cancel:
                raise KeyboardInterrupt
            raise ConnectionResetError

        def denied(i):
            with self.assertRaises(manager.Busy):
                manager.run(north, ("profile", "media")[i % 2], self.fail, timeout=0, scope="public")

        with ThreadPoolExecutor(64) as pool:
            first = [pool.submit(manager.run, north, "media", lambda i=i: hold(i == 0), scope="public")
                     for i in range(4)]
            try:
                entered.wait(timeout=10)
                for future in [pool.submit(denied, i) for i in range(256)]:
                    future.result(10)
                self.assertEqual(manager.snapshot(north, "profile")["active"], 4)
                self.assertEqual(manager.snapshot(north, "media")["inFlight"], 4)
                self.assertEqual(manager.snapshot(north, "profile")["failures"], 0)
            finally:
                release.set()
            for i, task in enumerate(first):
                with self.assertRaises(KeyboardInterrupt if i == 0 else ConnectionResetError):
                    task.result(10)
            limited = manager.snapshot(north, "media")
            self.assertEqual((limited["active"], limited["inFlight"], limited["limit"]), (0, 0, 2))
            results = [pool.submit(manager.run, north, "media", lambda i=i: i, scope="public")
                       for i in range(256)]
            self.assertEqual([result.result(10) for result in results], list(range(256)))
            self.assertEqual(manager.snapshot(north, "media")["active"], 0)
            self.assertEqual(manager.snapshot(north, "media")["limit"], 4)

    def test_adaptive_limit_is_per_operation_and_recovers_after_success(self):
        node = self.install(replica("north", workers=6))["north"]
        def send():
            raise ConnectionResetError
        for _ in range(4):
            with self.assertRaises(ConnectionResetError):
                manager.run(node, "media", send, scope="public")
        limited = manager.snapshot(node, "media")["limit"]
        self.assertLess(limited, 6)
        self.assertGreaterEqual(limited, 1)
        self.assertEqual(manager.snapshot(node, "profile")["limit"], 6)
        for _ in range(48):
            manager.run(node, "media", dict, scope="public")
        self.assertEqual(manager.snapshot(node, "media")["limit"], 6)
        self.assertEqual(manager.snapshot(node, "media")["active"], 0)
