import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


class ProductionLauncherTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "scripts").mkdir()
        shutil.copy(Path(__file__).resolve().parents[1] / "scripts/run", self.root / "scripts")
        (self.root / "web/node_modules/.bin").mkdir(parents=True)
        (self.root / ".venv/bin").mkdir(parents=True)
        for name in ("node", "web/node_modules/.bin/next", ".venv/bin/python"):
            binary = self.root / name
            binary.write_text(
                "#!/usr/bin/env python3\nimport os, sys, json\n"
                "print(json.dumps([sys.argv[1:], dict(os.environ)]))\n"
            )
            binary.chmod(0o700)
        (self.root / ".env").write_text(
            "ARCHIVE_PUBLIC_ORIGIN=https://archive.example.org\n"
            "ARCHIVE_PASSWORD='example#pass$with&punctuation'\n"
            "DATABASE_URL=postgresql:///example\n"
            "ARCHIVE_TAILSCALE_HOSTS=internal.example.org\n"
            "R2_SECRET_ACCESS_KEY=private\n"
        )

    def launch(self, mode, **overrides):
        return subprocess.run(
            ["scripts/run", mode], check=False, cwd=self.root,
            env={"PATH": f"{self.root}:{os.defpath}", "HOME": str(self.root), **overrides},
            capture_output=True, text=True, timeout=5,
        )

    def test_server_startup_fails_closed_without_installing_dependencies(self):
        for values in (
            {"DATABASE_URL": ""}, {"ARCHIVE_PASSWORD": "short"},
            {"ARCHIVE_PUBLIC_ORIGIN": "http://archive.example.org"},
            {"ARCHIVE_PUBLIC_ORIGIN": "https://user@archive.example.org"},
            {"ARCHIVE_PUBLIC_ORIGIN": "https://archive.example.org/path"},
        ):
            result = self.launch("--production-backend", **values)
            self.assertEqual(result.returncode, 2)
            self.assertIn(next(iter(values)), result.stderr)
            self.assertNotIn("example#pass", result.stderr)

    def test_build_and_backend_use_same_socket_and_keep_secrets_out_of_node(self):
        result = self.launch("--production-backend")
        self.assertEqual(result.returncode, 0, result.stderr)
        args, backend = json.loads(result.stdout)
        self.assertEqual(args, ["-m", "worker.dev"])
        self.assertEqual(backend["ARCHIVE_PRODUCTION"], "1")
        self.assertEqual(backend["ARCHIVE_PASSWORD"], "example#pass$with&punctuation")
        self.assertFalse(backend.get("ARCHIVE_TAILSCALE_HOSTS"))
        result = self.launch("--build")
        self.assertEqual(result.returncode, 0, result.stderr)
        args, build = json.loads(result.stdout)
        self.assertEqual(args[-1], "build")
        self.assertEqual(build["ARCHIVE_API_SOCKET"], str(self.root / ".runtime/archive-api.sock"))
        self.assertEqual(build["ARCHIVE_API_SOCKET"], backend["ARCHIVE_API_SOCKET"])
        for key in ("DATABASE_URL", "ARCHIVE_PASSWORD", "R2_SECRET_ACCESS_KEY"):
            self.assertNotIn(key, build)
        self.assertFalse(build.get("ARCHIVE_TAILSCALE_HOSTS"))
