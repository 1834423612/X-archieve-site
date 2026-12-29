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
            {"DATABASE_URL": ""},
            {"ARCHIVE_PUBLIC_ORIGIN": "http://archive.example.org"},
            {"ARCHIVE_PUBLIC_ORIGIN": "https://user@archive.example.org"},
            {"ARCHIVE_PUBLIC_ORIGIN": "https://archive.example.org/path"},
        ):
            result = self.launch("--production-backend", **values)
            self.assertEqual(result.returncode, 2)
            self.assertIn(next(iter(values)), result.stderr)
            self.assertNotIn("example#pass", result.stderr)

    def test_production_uses_site_login_without_a_basic_password(self):
        result = self.launch("--production-backend", ARCHIVE_PASSWORD="", ARCHIVE_REQUIRE_LOGIN="0")
        self.assertEqual(result.returncode, 0, result.stderr)
        _, env = json.loads(result.stdout)
        self.assertEqual(env["ARCHIVE_REQUIRE_LOGIN"], "1")

    def test_development_also_enforces_site_login(self):
        (self.root / "requirements.txt").touch()
        (self.root / ".venv/.archive-requirements").touch()
        result = self.launch("--backend-only", ARCHIVE_REQUIRE_LOGIN="0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)[1]["ARCHIVE_REQUIRE_LOGIN"], "1")

    def test_activated_panel_venv_is_supported_without_local_venv(self):
        panel = self.root / "panel-venv"
        (self.root / ".venv").rename(panel)
        result = self.launch("--production-backend", VIRTUAL_ENV=str(panel))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)[0], ["-m", "worker.dev"])

    def test_site_admin_proxy_knows_the_launcher_mode_without_private_credentials(self):
        (self.root / "web/.next").mkdir()
        (self.root / "web/.next/BUILD_ID").write_text("test")
        for mode in ("--frontend-only", "--build", "--production-web"):
            with self.subTest(mode=mode):
                result = self.launch(
                    mode, ARCHIVE_PRODUCTION="1" if mode == "--frontend-only" else "0",
                    ARCHIVE_REQUIRE_LOGIN="0", FXEMBED_GATE_TOKEN_FILE="private-file",
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                _, env = json.loads(result.stdout)
                self.assertEqual(env["ARCHIVE_PRODUCTION"], "0" if mode == "--frontend-only" else "1")
                self.assertEqual(env["ARCHIVE_REQUIRE_LOGIN"], "1")
                self.assertEqual(env["ARCHIVE_PUBLIC_ORIGIN"], "https://archive.example.org")
                self.assertNotIn("FXEMBED_GATE_TOKEN_FILE", env)
                self.assertNotIn("ARCHIVE_PASSWORD", env)
                self.assertNotIn("DATABASE_URL", env)

    def test_frontend_only_receives_public_r2_host_for_csp(self):
        for mode, expected in (("direct", "https://"+"a"*32+".r2.cloudflarestorage.com"), ("worker", "")):
            result = self.launch("--build", ARCHIVE_STORAGE="r2", R2_ACCOUNT_ID="a"*32, R2_BUCKET="example",
                                 R2_READ_MODE=mode, R2_ACCESS_KEY_ID="private-key")
            self.assertEqual(result.returncode, 0, result.stderr)
            _, env = json.loads(result.stdout)
            self.assertEqual(env.get("R2_DIRECT_ORIGIN"), expected)
            self.assertFalse(set(env).intersection({"R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_ACCOUNT_ID"}))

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
        self.assertEqual(build["ARCHIVE_REQUIRE_LOGIN"], "1")
