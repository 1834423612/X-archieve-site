import hashlib
import stat
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from flask import Flask
from werkzeug.security import check_password_hash

from worker import site_auth
from worker.database import connect

CREDS = {"username": "Reader_1", "password": "测试账号 password 123 "}
FLAGS = (
    "canCaptureAccount",
    "canCapturePost",
    "canDeletePost",
    "canDeleteMedia",
    "canViewProtected",
    "canExport",
)


class SiteAuthTests(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.enterContext(
            patch.object(site_auth, "connect", return_value=nullcontext(self.db))
        )
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(site_auth, "ROOT", root))
        self.path = root / ".state/admin-setup.txt"
        self.app = Flask(__name__)
        self.app.testing = True
        self.app.register_blueprint(site_auth.auth)
        self.client = self.app.test_client()
        site_auth.prepare()
        self.code = self.path.read_text().strip()

    def register(self, client=None, **fields):
        return (client or self.client).post(
            "/api/auth/register", json={**CREDS, **fields}
        )

    def test_setup_is_local_private_idempotent_and_only_consumed_on_success(self):
        self.assertRegex(self.code, r"^[a-zA-Z0-9_-]{43}$")
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        site_auth.prepare()
        self.assertEqual(self.path.read_text().strip(), self.code)
        self.assertEqual(
            self.client.get("/api/auth/session").json,
            {"user": None, "setupRequired": True},
        )
        self.assertEqual(self.register(setupCode="a" * 43).status_code, 403)
        first = self.register()
        self.assertEqual(first.status_code, 201)
        user = first.json["user"]
        self.assertEqual(
            user,
            {
                "id": user["id"],
                "username": CREDS["username"],
                "role": "user",
                **dict.fromkeys(FLAGS, False),
            },
        )
        self.assertEqual(
            self.client.get("/api/auth/session").json,
            {"user": user, "setupRequired": True},
        )
        self.assertEqual(
            self.register(username="READER_1", setupCode=self.code).status_code, 409
        )
        self.assertTrue(self.path.exists())
        admin = self.register(username="Owner", setupCode=self.code)
        self.assertEqual(admin.status_code, 201)
        self.assertEqual(admin.json["user"]["role"], "admin")
        self.assertTrue(all(admin.json["user"][flag] for flag in FLAGS))
        self.assertFalse(self.client.get("/api/auth/session").json["setupRequired"])
        self.assertEqual(
            self.register(username="Other", setupCode=self.code).status_code, 403
        )
        self.assertFalse(self.path.exists())
        site_auth.prepare()
        self.assertFalse(self.path.exists())
        self.assertIsNone(self.db.execute("SELECT FROM site_admin_setup").fetchone())

    def test_missing_or_untrusted_file_gets_a_new_code(self):
        self.path.unlink()
        site_auth.prepare()
        self.assertNotEqual(self.code, self.path.read_text().strip())
        self.assertEqual(self.register(setupCode=self.code).status_code, 403)
        self.path.write_text("b" * 43)
        site_auth.prepare()
        self.assertEqual(self.register(setupCode="b" * 43).status_code, 403)

    def test_setup_rejects_a_world_readable_code_and_cannot_follow_symlinks(self):
        self.path.chmod(0o644)
        site_auth.prepare()
        self.assertNotEqual(self.path.read_text().strip(), self.code)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        target = self.path.with_suffix(".other")
        self.path.rename(target)
        saved = target.read_text()
        self.path.symlink_to(target)
        site_auth.prepare()
        self.assertFalse(self.path.is_symlink())
        self.assertNotEqual(self.path.read_text(), saved)
        self.assertEqual(target.read_text(), saved)

    def test_cached_identity_never_follows_a_reused_app_context(self):
        seen = []

        @self.app.after_request
        def capture_identity(response):
            seen.append(site_auth.current_user())
            return response

        with self.app.app_context():
            registration = self.register(setupCode=self.code)
            self.assertEqual(registration.status_code, 201)
            self.assertEqual(seen[-1], registration.json["user"])
            self.assertEqual(self.client.get("/api/auth/users").status_code, 200)
            stranger = self.app.test_client()
            self.assertEqual(stranger.get("/api/auth/users").status_code, 401)
            self.assertIsNone(seen[-1])

    def test_session_rotates_expires_and_logout_revokes_only_this_device(self):
        first = self.register()
        cookie = self.client.get_cookie("xarchive_session")
        self.assertRegex(cookie.value, r"^[a-zA-Z0-9_-]{43}$")
        self.assertEqual(cookie.path, "/")
        self.assertTrue(cookie.http_only)
        self.assertFalse(cookie.secure)
        self.assertEqual(cookie.same_site, "Lax")
        self.assertEqual(cookie.max_age, 2592000)
        row = self.db.execute("""SELECT password_hash,token_hash,expires_at=now()+interval '30 days' valid
                                 FROM site_users JOIN site_sessions ON user_id=id""").fetchone()
        self.assertTrue(row["password_hash"].startswith("scrypt:"))
        self.assertTrue(check_password_hash(row["password_hash"], CREDS["password"]))
        self.assertEqual(
            row["token_hash"], hashlib.sha256(cookie.value.encode()).digest()
        )
        self.assertTrue(row["valid"])
        bad = self.client.post(
            "/api/auth/login", json={**CREDS, "password": CREDS["password"].strip()}
        )
        self.assertEqual(bad.status_code, 401)
        login = self.client.post(
            "/api/auth/login",
            json={**CREDS, "username": "reader_1"},
            base_url="https://localhost",
        )
        self.assertEqual(login.json, first.json)
        fresh = self.client.get_cookie("xarchive_session")
        self.assertTrue(fresh.secure)
        self.assertNotEqual(cookie.value, fresh.value)
        other = self.app.test_client()
        other.set_cookie("xarchive_session", cookie.value)
        self.assertIsNone(other.get("/api/auth/session").json["user"])
        self.assertEqual(
            other.post(
                "/api/auth/login", json=CREDS, headers={"X-Forwarded-Proto": "https"}
            ).status_code,
            200,
        )
        self.assertTrue(other.get_cookie("xarchive_session").secure)
        logout = self.client.post(
            "/api/auth/logout", json={}, base_url="https://localhost"
        )
        self.assertEqual(logout.json, {"user": None})
        self.assertIn("Max-Age=0", logout.headers["Set-Cookie"])
        self.client.set_cookie("xarchive_session", fresh.value)
        self.assertIsNone(self.client.get("/api/auth/session").json["user"])
        self.assertEqual(
            other.get("/api/auth/session").json["user"], first.json["user"]
        )
        self.db.execute("UPDATE site_sessions SET expires_at=now()")
        self.assertIsNone(other.get("/api/auth/session").json["user"])

    def test_only_admin_can_change_a_subset_and_grants_take_effect_immediately(self):
        self.assertEqual(self.client.get("/api/auth/users").status_code, 401)
        ordinary = self.register().json["user"]
        url = f"/api/auth/users/{ordinary['id']}"
        self.assertEqual(self.client.get("/api/auth/users").status_code, 403)
        self.assertEqual(
            self.client.patch(url, json={"canCapturePost": True}).status_code, 403
        )
        owner = self.app.test_client()
        admin = self.register(owner, username="Owner", setupCode=self.code).json["user"]
        self.assertCountEqual(
            owner.get("/api/auth/users").json["users"], [ordinary, admin]
        )
        for bad in (
            {},
            {"role": "admin"},
            {"canDeletePost": 1},
            {"canDeletePost": None},
            ["wrong"],
        ):
            self.assertEqual(owner.patch(url, json=bad).status_code, 400)
        self.assertEqual(
            owner.patch(
                f"/api/auth/users/{admin['id']}", json={"canDeletePost": False}
            ).status_code,
            403,
        )
        self.assertEqual(
            owner.patch("/api/auth/users/0", json={"canDeletePost": True}).status_code,
            404,
        )
        permissions = dict.fromkeys(FLAGS, True)
        self.assertEqual(
            owner.patch(url, json=permissions).json["user"], {**ordinary, **permissions}
        )
        self.assertEqual(
            self.client.get("/api/auth/session").json["user"],
            {**ordinary, **permissions},
        )
        owner.patch(url, json={"canDeleteMedia": False})
        permissions["canDeleteMedia"] = False
        self.assertEqual(
            self.client.get("/api/auth/session").json["user"],
            {**ordinary, **permissions},
        )

    def test_admin_details_include_only_the_chosen_users_bindings_beyond_the_shared_inbox(self):
        member = self.register().json["user"]
        path = f"/api/auth/users/{member['id']}"
        self.assertEqual(self.app.test_client().get(path).status_code, 401)
        self.assertEqual(self.client.get(path).status_code, 403)
        admin = self.app.test_client()
        self.register(admin, username="Owner", setupCode=self.code)
        self.db.execute(
            """WITH others AS (
                   INSERT INTO site_users(username,password_hash)
                   SELECT 'fixture_' || n,'disabled' FROM generate_series(1,21) n
                   RETURNING id
               )
               INSERT INTO site_bindings(owner_id,handle,state,requested_at)
               SELECT id,'other_' || n,'pending',now()-interval '1 day'
               FROM others CROSS JOIN generate_series(1,5) n"""
        )
        self.db.execute(
            """INSERT INTO site_bindings(owner_id,handle,state,decided_at)
               VALUES (%s,'awaiting','pending',NULL), (%s,'yes','approved',now()),
                      (%s,'no','declined',now())""",
            (member["id"],) * 3,
        )
        directory = admin.get("/api/auth/users").json
        self.assertEqual(len(directory["users"]), 23)
        self.assertEqual(directory["pendingCounts"][str(member["id"])], 1)
        self.assertEqual(sum(directory["pendingCounts"].values()), 106)
        detail = admin.get(path).json
        self.assertEqual(set(detail), {"user", "createdAt", "bindings"})
        self.assertEqual(detail["user"], member)
        self.assertTrue(detail["createdAt"])
        rows = detail["bindings"]
        self.assertEqual(rows[0]["state"], "pending")
        self.assertCountEqual([r["handle"] for r in rows], ["awaiting", "yes", "no"])
        for row in rows:
            self.assertEqual(set(row), {"id", "handle", "state", "requestedAt", "decidedAt"})
            self.assertEqual(row["decidedAt"] is None, row["state"] == "pending")
        self.assertEqual(admin.get("/api/auth/users/0").status_code, 404)
        self.assertEqual(admin.get("/api/auth/session").json["user"]["role"], "admin")

    def test_login_rechecks_the_hash_after_interleaved_password_change(self):
        self.register()
        self.client.post("/api/auth/logout", json={})

        def change_after_check(stored, password):
            matched = check_password_hash(stored, password)
            self.db.execute("UPDATE site_users SET password_hash='changed'")
            return matched

        with patch.object(site_auth, "check_password_hash", side_effect=change_after_check):
            response = self.client.post("/api/auth/login", json=CREDS)
        self.assertEqual(response.status_code, 401)
        self.assertIsNone(response.headers.get("Set-Cookie"))
        self.assertIsNone(self.db.execute("SELECT FROM site_sessions").fetchone())

    def test_invalid_credentials_and_privilege_injection(self):
        for bad in (
            {"role": "admin"},
            {"canViewProtected": True},
            {"canDeleteMedia": True},
            {"password": "short"},
            {"password": " " * 12},
            {"password": "a" * 129},
            {"username": "-bad"},
            {"username": "x" * 33},
            {"setupCode": False},
        ):
            self.assertEqual(self.register(**bad).status_code, 400)
        self.assertIsNone(self.db.execute("SELECT FROM site_users").fetchone())
        self.assertEqual(
            self.client.post("/api/auth/logout", data="{}").status_code, 415
        )

    def test_protected_visibility_is_separate_from_capture_and_deletion_grants(self):
        ordinary = self.register().json["user"]
        url = f"/api/auth/users/{ordinary['id']}"
        owner = self.app.test_client()
        self.register(owner, username="Owner", setupCode=self.code)
        grant = {"canViewProtected": True}
        self.assertEqual(self.client.patch(url, json=grant).status_code, 403)
        self.assertEqual(
            owner.patch(url, json=grant).json["user"], {**ordinary, **grant}
        )
        self.assertTrue(
            self.client.get("/api/auth/session").json["user"]["canViewProtected"]
        )
        owner.patch(
            url,
            json={
                "canViewProtected": False,
                "canCaptureAccount": True,
                "canCapturePost": True,
            },
        )
        self.assertEqual(
            self.client.get("/api/auth/session").json["user"],
            {
                **ordinary,
                "canCaptureAccount": True,
                "canCapturePost": True,
                "canViewProtected": False,
            },
        )

    def test_login_limits_are_shared_between_clients_and_have_a_fixed_expiry(self):
        self.register()
        with patch.object(
            site_auth, "check_password_hash", return_value=False
        ) as verify:
            for i in range(10):
                attempt = self.app.test_client().post(
                    "/api/auth/login",
                    json=CREDS,
                    environ_overrides={"REMOTE_ADDR": f"192.0.2.{i}"},
                )
                self.assertEqual(attempt.status_code, 401)
            blocked = self.client.post(
                "/api/auth/login", json={**CREDS, "username": "reader_1"}
            )
            self.assertEqual(blocked.status_code, 429)
            self.assertGreater(int(blocked.headers["Retry-After"]), 0)
            self.assertEqual(verify.call_count, 10)
        self.db.execute("UPDATE site_auth_attempts SET expires_at=now()")
        self.assertEqual(
            self.client.post("/api/auth/login", json=CREDS).status_code, 200
        )

    def test_registration_rate_limit_runs_before_scrypt(self):
        with patch.object(
            site_auth, "generate_password_hash", return_value="unused"
        ) as hasher:
            for _ in range(10):
                self.assertEqual(self.register(setupCode="bad").status_code, 403)
            self.assertEqual(self.register(username="other").status_code, 429)
            self.assertEqual(hasher.call_count, 10)
        self.assertTrue(self.path.exists())
