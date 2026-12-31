import os
import socket
import stat
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

from worker import dev, jobs


class DevTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "runtime" / "worker.sock"
        (self.root / "worker").mkdir()
        (self.root / "db").mkdir()
        self.enterContext(
            patch.dict(os.environ, {"ARCHIVE_PASSWORD": "", "ARCHIVE_MEDIA_WORKERS": "1"})
        )
        self.enterContext(patch("worker.dev.migrate"))
        self.enterContext(patch("worker.dev.recover_exclusions"))

    def test_dev_refreshes_public_limits_together_without_touching_production(self):
        rates = {"ARCHIVE_SOURCE_WORKERS": "24", "ARCHIVE_POOL_WORKERS": "6", "ARCHIVE_POOL_ARTICLES": "1",
                 "ARCHIVE_POOL_RPM": "500", "ARCHIVE_FXEMBED_RPM": "1000",
                 "ARCHIVE_REPLY_QUEUE_LIMIT": "48"}
        (self.root / ".env").write_text("".join(f"{k}={v}\n" for k, v in rates.items()))
        with patch.dict(os.environ, {"ARCHIVE_SOURCE_WORKERS": "2"}, clear=True):
            dev.load_dev_ingest(self.root)
            self.assertEqual(dict(os.environ), rates)
        with patch.dict(os.environ, {"ARCHIVE_REPLY_QUEUE_LIMIT": "0"}, clear=True):
            dev.load_dev_ingest(self.root)
            self.assertEqual(os.environ["ARCHIVE_REPLY_QUEUE_LIMIT"], "0")
        with patch.dict(os.environ, {"ARCHIVE_PRODUCTION": "1"}, clear=True):
            dev.load_dev_ingest(self.root)
            self.assertNotIn("ARCHIVE_SOURCE_WORKERS", os.environ)

    def test_auto_limits_are_local_and_scope_only_the_pool(self):
        from worker import media_queue, pool_client

        public = "ARCHIVE_POOL_WORKERS=auto\nARCHIVE_POOL_RPM='auto'\n"
        (self.root / ".env").write_text(public + "ARCHIVE_FXEMBED_RPM=auto\nARCHIVE_SOURCE_WORKERS=auto\n")
        marker = self.root / ".state" / "fx-pool" / "capacity.json"
        marker.parent.mkdir(parents=True)
        with patch.dict(os.environ, {}, clear=True), patch.object(media_queue, "CAPACITY", marker):
            dev.load_dev_ingest(self.root)
            self.assertEqual(dict(os.environ), {"ARCHIVE_POOL_WORKERS": "auto", "ARCHIVE_POOL_RPM": "auto"})
            self.addCleanup(media_queue.pool_ceiling.cache_clear)

            def limits(content):
                marker.write_text(content)
                media_queue.pool_ceiling.cache_clear()
                return media_queue.pool_workers(), pool_client.request_rpm()

            self.assertEqual(limits('{}'), (2, 200))
            self.assertEqual(limits('{"accounts": 1,"totalLimit":750,"maxInFlight":6}'), (6, 750))
            self.assertEqual(limits('{"accounts": 2,"totalLimit":1500,"maxInFlight":12}'), (12, 1500))
            self.assertEqual(limits('{"accounts": 5,"totalLimit":3750,"maxInFlight":30}'), (30, 3750))
            self.assertEqual(limits('{"accounts": 30,"totalLimit":22500,"maxInFlight":180}'), (32, 22500))
            self.assertEqual(limits('{"accounts": 1,"totalLimit":3750,"maxInFlight":30}'), (2, 200))
            self.assertEqual(limits('{"accounts": true,"totalLimit":750,"maxInFlight":6}'), (2, 200))
            self.assertEqual(limits('x' * 3000), (2, 200))
            os.environ.update(ARCHIVE_POOL_WORKERS="8", ARCHIVE_POOL_RPM="400")
            self.assertEqual(limits('{"accounts": 5,"totalLimit":3750,"maxInFlight":30}'), (8, 400))

    def test_reload_loads_only_export_settings_and_preserves_explicit_shell_limits(self):
        env = self.root / ".env"
        env.write_text("ARCHIVE_EXPORT_MODE=worker\nARCHIVE_EXPORT_DAY_CALLS='330'\n"
                       "ARCHIVE_EXPORT_CHANNEL=0\nARCHIVE_EXPORT_MONTH_BYTES=5368709120\n"
                       "ARCHIVE_EXPORT_OTHER=ignore\nARCHIVE_EXPORT_DIR=/ignore\n")
        with patch.dict(os.environ, {"ARCHIVE_EXPORT_DAY_CALLS":"210"},clear=True):
            dev.load_dev_ingest(self.root)
            self.assertEqual(dict(os.environ), {
                "ARCHIVE_EXPORT_MODE":"worker", "ARCHIVE_EXPORT_DAY_CALLS":"210",
                "ARCHIVE_EXPORT_CHANNEL":"0","ARCHIVE_EXPORT_MONTH_BYTES":"5368709120",
            })
        with patch.dict(os.environ, {"ARCHIVE_PRODUCTION":"1"},clear=True):
            dev.load_dev_ingest(self.root)
            self.assertNotIn("ARCHIVE_EXPORT_MODE", os.environ)

    def test_no_default_tcp_or_relative_path(self):
        for value in ("", "relative.local"):
            with patch.dict(os.environ, {"ARCHIVE_API_SOCKET": value}), self.assertRaises(SystemExit):
                dev.main()

    def test_mirror_can_stop_without_stopping_pool_or_official_coordination(self):
        from worker import official_gate, pool_client, sources

        key = "FXEMBED_MIRROR_ENABLED"
        (self.root / ".env").write_text(f"{key}=0\nDATABASE_URL=ignored\n")
        settings = {
            "FXEMBED_SECONDARY_ORIGIN": "https://mirror.example.org",
            "FXEMBED_PROFILE_ORIGIN": "https://fallback.example.org",
            "FXEMBED_POOL_ORIGIN": pool_client.ORIGIN,
            "FXEMBED_GATE_TOKEN_FILE": str(self.root / "gate"),
            "ARCHIVE_MEDIA_WORKER_URL": "https://ingest.example.org",
        }
        with patch.dict(os.environ, settings, clear=True):
            dev.load_dev_ingest(self.root)
            self.assertIsNone(sources.secondary_origin())
            self.assertIsNone(sources.profile_mirror_origin())
            self.assertNotIn("mirror", jobs.queue_lanes())
            self.assertEqual(jobs.queue_lanes().count("pool"), 2)
            self.assertEqual(official_gate._path(), self.root / "gate")
            self.assertNotIn("DATABASE_URL", os.environ)
        with patch.dict(os.environ, {**settings, key: "1"}, clear=True):
            dev.load_dev_ingest(self.root)
            self.assertEqual(sources.secondary_origin(), settings["FXEMBED_SECONDARY_ORIGIN"])
            os.environ.pop("FXEMBED_SECONDARY_ORIGIN")
            self.assertEqual(sources.profile_mirror_origin(), settings["FXEMBED_PROFILE_ORIGIN"])
        with patch.dict(os.environ, {**settings, "ARCHIVE_PRODUCTION": "1"}, clear=True):
            dev.load_dev_ingest(self.root)
            self.assertNotIn(key, os.environ)

    def test_reload_reads_only_the_ingest_pair_and_respects_process_overrides(self):
        url, token = "ARCHIVE_MEDIA_WORKER_URL", "ARCHIVE_MEDIA_WORKER_TOKEN"
        before = dev.snapshot(self.root)
        (self.root / ".env").write_text(
            f"export {url}='https://ingest.invalid'\n{token}=test-local\nDATABASE_URL=other\n"
        )
        self.assertNotEqual(dev.snapshot(self.root), before)
        with patch.dict(os.environ, {"ARCHIVE_STORAGE": "r2"}, clear=True):
            dev.load_dev_ingest(self.root)
            self.assertEqual(os.environ[url], "https://ingest.invalid")
            self.assertEqual(os.environ[token], "test-local")
            self.assertNotIn("DATABASE_URL", os.environ)
        with patch.dict(os.environ, {"ARCHIVE_STORAGE": "r2", url: "external"}, clear=True):
            dev.load_dev_ingest(self.root)
            self.assertNotIn(token, os.environ)
            self.assertEqual(os.environ[url], "external")
        with patch.dict(os.environ, {"ARCHIVE_STORAGE": "r2", "ARCHIVE_PRODUCTION": "1"}, clear=True):
            dev.load_dev_ingest(self.root)
            self.assertNotIn(url, os.environ)

    def test_refuse_existing_file_or_running_listener_and_remove_only_owned_socket(self):
        self.path.parent.mkdir()
        self.path.write_text("untouched")
        with self.assertRaises(FileExistsError), dev.listener(self.path):
            self.fail("Replaced a file")
        self.assertEqual(self.path.read_text(), "untouched")
        self.path.unlink()
        with dev.listener(self.path) as server:
            self.assertEqual(server.family, socket.AF_UNIX)
            self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
            with self.assertRaises(FileExistsError), dev.listener(self.path):
                self.fail("Stole an active socket")
            self.path.unlink()
            self.path.write_text("replacement")
        self.assertEqual(self.path.read_text(), "replacement")

    def test_restart_with_stale_socket_and_watch_sql_and_python_only(self):
        self.path.parent.mkdir()
        with socket.socket(socket.AF_UNIX) as stale:
            stale.bind(str(self.path))
        with dev.listener(self.path):
            self.assertTrue(self.path.is_socket())
        self.assertFalse(self.path.exists())
        old = dev.snapshot(self.root)
        (self.root / "worker" / "ignored.log").touch()
        self.assertEqual(dev.snapshot(self.root), old)
        (self.root / ".state" / "fx-pool").mkdir(parents=True, exist_ok=True)
        (self.root / ".state" / "fx-pool" / "service-token").touch()
        self.assertEqual(dev.snapshot(self.root), old)
        for filename in ("db/002.sql", "worker/changed.py", ".state/fx-pool/enabled", ".state/fx-pool/capacity.json"):
            (self.root / filename).touch()
            current = dev.snapshot(self.root)
            self.assertNotEqual(current, old)
            old = current

    def request(self, host):
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(2)
            sock.connect(str(self.path))
            conn = HTTPConnection(host)
            conn.sock = sock
            conn.request("GET", "/api/unknown", headers={"Connection": "close"})
            with conn.getresponse() as response:
                response.read()
                return response.status

    def test_reload_waits_for_download_while_waitress_stays_readable(self):
        started = threading.Event()
        draining = threading.Event()
        completed = threading.Event()
        shutdown = threading.Event()

        def run(lane, stopped):
            if lane == "download":
                started.set()
                stopped.wait(4)
                draining.set()
                completed.wait(4)
            else:
                stopped.wait(4)

        with patch("worker.jobs.run_queue", side_effect=run), ThreadPoolExecutor(1) as executor:
            task = executor.submit(dev.serve, self.path, shutdown, root=self.root)
            try:
                self.assertTrue(started.wait(2))
                self.assertEqual(self.request("localhost"), 404)
                (self.root / "worker" / "changed.py").touch()
                self.assertTrue(draining.wait(2))
                self.assertFalse(task.done())
                self.assertEqual(self.request("localhost"), 404)
                self.assertEqual(self.request("evil.example"), 403)
            finally:
                completed.set()
            self.assertTrue(task.result(3))
        self.assertFalse(self.path.exists())

    def test_stop_during_claim_rolls_back_before_starting_next_job(self):
        stopping = threading.Event()

        def claim(*args, **kwargs):
            stopping.set()
            return {"state": "leased"}

        with (
            patch("worker.jobs.connect") as connect,
            patch("worker.jobs.claim", side_effect=claim),
            patch("worker.jobs.process") as run,
        ):
            self.assertFalse(jobs.tick(lane="download", stopped=stopping))
            connect.return_value.__enter__.return_value.rollback.assert_called_once()
            run.assert_not_called()
