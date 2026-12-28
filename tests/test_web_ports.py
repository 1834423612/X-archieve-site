"""Exercise the real launcher on isolated loopback ports without a DB or Next build."""

import json
import os
import select
import shutil
import socket
import subprocess
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path


class WebPortTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for directory in ("scripts", "web/node_modules/.bin", "web/.next", ".runtime"):
            (self.root / directory).mkdir(parents=True)
        shutil.copy(Path(__file__).resolve().parents[1] / "scripts/run", self.root / "scripts")
        (self.root / "web/.next/BUILD_ID").write_text("fixture")
        node = self.root / "node"
        node.write_text(
            """#!/usr/bin/env python3
import json, os, socket, sys
port = int(sys.argv[sys.argv.index('--port') + 1])
assert port != 3000
assert int(os.environ["ARCHIVE_WEB_PORT"]) == port
assert os.environ["ARCHIVE_REQUIRE_LOGIN"] == "1"
with socket.socket() as listener:
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind((sys.argv[sys.argv.index('--hostname') + 1], port))
    listener.listen()
    print(json.dumps([sys.argv[2], port]), flush=True)
    while True:
        client, address = listener.accept()
        with client:
            client.sendall(b'fixture')
"""
        )
        node.chmod(0o700)
        (self.root / "web/node_modules/.bin/next").symlink_to(node)
        self.busy = self.enterContext(socket.socket())
        self.busy.bind(("127.0.0.1", 0))
        self.busy.listen()
        self.base = self.busy.getsockname()[1]
        self.env = {
            "HOME": str(self.root),
            "PATH": f"{self.root}:{os.defpath}",
            "ARCHIVE_WEB_PORT": str(self.base),
            "ARCHIVE_PUBLIC_ORIGIN": "https://archive.example.org",
        }
        self.current = self.root / ".runtime/web.port"
        self.production = self.root / ".runtime/production-web.port"

    @contextmanager
    def server(self, mode):
        with subprocess.Popen(
            ["scripts/run", mode], cwd=self.root, env=self.env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as process:
            try:
                self.assertTrue(select.select([process.stdout], [], [], 6)[0])
                line = process.stdout.readline()
                if not line:
                    self.fail(process.stderr.read())
                action, port = json.loads(line)
                self.assertEqual(action, "start" if mode == "--production-web" else "dev")
                self.assertEqual(int(self.current.read_text()), port)
                with socket.create_connection(("127.0.0.1", port), timeout=2) as client:
                    self.assertEqual(client.recv(20), b"fixture")
                yield port
            finally:
                process.terminate()
                process.wait(timeout=4)

    def test_production_prefers_its_last_port_even_after_dev_runs(self):
        with self.server("--production-web") as chosen:
            self.assertNotEqual(chosen, self.base)
            self.assertEqual(int(self.production.read_text()), chosen)
        self.busy.close()
        with self.server("--frontend-only") as dev:
            self.assertEqual(dev, self.base)
        with self.server("--production-web") as restarted:
            self.assertEqual(restarted, chosen)

    def test_busy_development_falls_back_but_duplicate_launcher_cannot_replace_it(self):
        with self.server("--frontend-only") as chosen:
            self.assertNotEqual(chosen, self.base)
            result = subprocess.run(
                ["scripts/run", "--production-web"], cwd=self.root,
                env=self.env, capture_output=True, text=True, timeout=4,
            )
            self.assertEqual(result.returncode, 2)
            self.assertIn("已在运行", result.stderr)
            self.assertEqual(int(self.current.read_text()), chosen)
            self.assertFalse(self.production.exists())

    def test_busy_or_invalid_saved_port_is_replaced(self):
        self.production.write_text("invalid\n")
        with self.server("--production-web") as first:
            self.assertNotEqual(first, self.base)
        with socket.socket() as occupied:
            occupied.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            occupied.bind(("127.0.0.1", first))
            occupied.listen()
            with self.server("--production-web") as next_port:
                self.assertNotIn(next_port, (self.base, first))
                self.assertEqual(int(self.production.read_text()), next_port)

    def test_invalid_preferred_port_does_not_replace_previous_selection(self):
        self.current.write_text("3100\n")
        for invalid in ("0", "65536", "3000;echo bad"):
            result = subprocess.run(
                ["scripts/run", "--frontend-only"], cwd=self.root,
                env={**self.env, "ARCHIVE_WEB_PORT": invalid},
                capture_output=True, text=True, timeout=4,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("ARCHIVE_WEB_PORT", result.stderr)
            self.assertEqual(self.current.read_text(), "3100\n")
