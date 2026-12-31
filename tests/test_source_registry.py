"""The policy loader is pure. Tests never read site configuration or send traffic."""

import json
import os
import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from worker import media_queue, pool_client, public_sources, sources
from worker import source_registry as registry


class SourceRegistry(TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            "FXEMBED_MIRROR_ENABLED": "1", "FXEMBED_SECONDARY_ORIGIN": "",
            "FXEMBED_PROFILE_ORIGIN": "", "ARCHIVE_FXEMBED_RPM": "360",
            "ARCHIVE_SOURCE_WORKERS": "12", "ARCHIVE_POOL_WORKERS": "8",
            "ARCHIVE_POOL_RPM": "460", "ARCHIVE_POOL_ARTICLES": "1",
        }))

    def use(self, *nodes):
        settings = registry.validate({"version": 1, "sources": list(nodes)})
        self.enterContext(patch.object(registry, "installed", return_value=settings))
        return settings

    def test_builtin_identity_limits_and_operations(self):
        self.use()
        self.assertEqual(sources.OFFICIAL, registry.source("official").origin)
        self.assertEqual(pool_client.ORIGIN, registry.source("pool").origin)
        self.assertEqual(registry.source("private").scope, "personal")
        self.assertEqual(registry.source("private").limits(), (1, 25))
        self.assertNotIn("conversation", registry.source("private").operations)
        self.assertEqual(registry.source("official").limits(), (12, 360))
        self.assertEqual(registry.source("pool").limits(), (8, 460))
        self.assertFalse(sources.secondary_origin())

    def test_new_compatible_reader_only_needs_data_and_respects_legacy_kill_switch(self):
        self.use({"id": "north", "driver": "fxembed", "origin": "https://north.example.org",
                  "operations": ["profile", "media"], "rpm": 5, "workers": 1})
        self.assertEqual(registry.peers()[0].origin, "https://north.example.org")
        self.assertIn("fxembed_node:north", public_sources.providers("media"))
        self.assertNotIn("fxembed_node:north", public_sources.providers("status"))
        self.assertNotIn("fxembed_node:north", public_sources.providers("conversation"))
        self.assertEqual(registry.source("north").limits(), (1, 5))
        with patch.dict(os.environ, FXEMBED_MIRROR_ENABLED="0"):
            self.assertFalse(sources.secondary_origin())
            self.assertNotIn("fxembed_node:north", public_sources.providers("media"))

    def test_caps_apply_to_real_lanes_and_never_enlarge_local_or_upstream_budgets(self):
        self.use({"id": "pool", "workers": 4, "rpm": 150, "operations": ["profile", "statuses"]},
                 {"id": "official", "workers": 3, "rpm": 100},
                 {"id": "private", "rpm": 16, "hourly": 700, "daily": 1000})
        self.assertEqual(media_queue.source_workers(), 3)
        self.assertEqual(media_queue.pool_workers(), 4)
        self.assertEqual(pool_client.request_rpm(), 150)
        self.assertFalse(pool_client.articles_enabled())
        self.assertAlmostEqual(sources.public_interval(True), 0.6)
        self.assertEqual(registry.source("private").limits(), (1, 16))
        with patch.object(pool_client, "enabled", return_value=True):
            self.assertIn("fxembed_pool", public_sources.providers("statuses"))
            self.assertNotIn("fxembed_pool", public_sources.providers("conversation"))
        with patch.dict(os.environ, ARCHIVE_SOURCE_WORKERS="1", ARCHIVE_POOL_RPM="100",
                        ARCHIVE_FXEMBED_RPM="40"):
            self.assertEqual(media_queue.source_workers(), 1)
            self.assertEqual(pool_client.request_rpm(), 100)
            self.assertAlmostEqual(sources.public_interval(True), 1.5)

    def test_invalid_config_is_atomic_and_does_not_echo_user_values(self):
        mirror = {"id": "north", "driver": "fxembed", "origin": "https://north.example.org"}
        for nodes in [
            [mirror, mirror], [mirror, {**mirror, "id": "other"}],
            [{"id": "official", "origin": "https://untrusted.example.org"}],
            [{"id": "pool", "token": "redaction-witness"}],
            [{"id": "private", "operations": ["conversation"]}],
            [{"id": "private", "rpm": 26}], [{"id": "private", "workers": 2}],
            [{"id": "private", "daily": 3001}], [{"id": "pool", "workers": True}],
            [{"id": "private", "enabled": 1}], [{"id": "pool", "rpm": 0}],
            [{**mirror, "id": "bad/../file"}], [{**mirror, "driver": "private"}],
            [{**mirror, "operations": ["login"]}], [{**mirror, "scope": "personal"}],
            [{**mirror, "access": "redaction-witness"}],
            *[[{**mirror, "origin": origin}] for origin in (
                "http://north.example.org", "https://localhost", "https://127.0.0.1",
                "https://user@north.example.org", "https://north.example.org/route",
                "https://north.example.org#x", "https://north.example.org:443",
                "https://foo.local", "https://x.internal", "https://bad..domain",
                "https://foo.example.org\n", registry.OFFICIAL_ORIGIN, pool_client.ORIGIN,
            )],
        ]:
            with self.subTest(nodes=nodes), self.assertRaises(registry.ConfigError) as caught:
                registry.validate({"version": 1, "sources": nodes})
            self.assertNotIn("redaction-witness", str(caught.exception))
        self.assertEqual(registry.validate({"version": 1, "sources": []})["private"].rpm, 25)

    def test_control_plane_checks_explicit_snapshots_and_only_exports_policy(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = root / "sources.json"
        with self.assertRaises(registry.ConfigError):
            registry.load(path, required=True)
        data = {"version": 1, "sources": [
            {"id": "west", "origin": "https://hidden.example.org", "driver": "fxembed",
             "rpm": 4, "workers": 2, "operations": ["profile", "status"]},
            {"id": "private", "hourly": 15, "daily": 20, "operations": ["status"]},
        ]}
        path.write_text(json.dumps(data))
        policy = registry.describe(registry.load(path, required=True))
        self.assertNotIn("hidden.example.org", json.dumps(policy))
        self.assertEqual(policy["west"], {
            "driver": "fxembed", "scope": "public", "enabled": True, "operations": ["profile", "status"],
            "workers": 2, "rpm": 4, "series": registry.load(path)["west"].series,
        })
        self.assertEqual(policy["private"]["hourly"], 15)
        self.assertEqual(policy["private"]["operations"], ["status"])
        self.assertNotIn("west", registry.installed())

    def test_published_example_is_valid_and_never_activates_extra_origins(self):
        policy = registry.load(Path("examples/sources.json"), required=True)
        self.assertTrue(any(n.peer for n in policy.values()))
        self.assertFalse(any(n.peer and n.enabled for n in policy.values()))

    def test_loading_local_snapshot_rejects_duplicate_keys_links_and_writable_files(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = root / "sources.json"
        for raw in ('{"version":1,"sources":[],"sources":[]}', 'null', '[]', 'X'*65537,
                    '{"version":true,"sources":[]}'):
            path.write_text(raw)
            with self.assertRaises(registry.ConfigError):
                registry.load(path)
        path.write_text(json.dumps({"version": 1, "sources": [{"id": "private", "rpm": 6}]}))
        path.chmod(0o666)
        with self.assertRaises(registry.ConfigError):
            registry.load(path)
        path.chmod(0o600)
        link = root / "link"
        link.symlink_to(path)
        with self.assertRaises(registry.ConfigError):
            registry.load(link)
        self.assertEqual(registry.load(path)["private"].rpm, 6)
        self.assertEqual(registry.load(root/"absent")["private"].rpm, 25)
