import os
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from worker import api, site_auth
from worker.database import connect

AUTH = "/api/auth/"
COOKIE = "xarchive_session"
VIEWER = "X-Archive-User"
CREDS = {"username": "sample_alice", "password": "sample passphrase A"}
OTHER = {"username": "sample_bob", "password": "sample passphrase B"}


class SiteSwitching(TestCase):
    def test_setup_admin_has_no_implicit_grants_after_demotion(self):
        with TemporaryDirectory() as root, patch.object(site_auth, "ROOT", Path(root)):
            site_auth.prepare()
            response = api.app.test_client().post(
                AUTH + "register",
                json={
                    **CREDS,
                    "username": "setup_admin",
                    "setupCode": (Path(root) / ".state/admin-setup.txt")
                    .read_text()
                    .strip(),
                },
            )
        self.assertEqual(response.status_code, 201)
        admin = response.json["user"]
        self.assertTrue(all(admin[name] for name in site_auth._PERMISSIONS))
        row = self.db.execute(
            "UPDATE site_users SET role='user' WHERE id=%s RETURNING *", (admin["id"],)
        ).fetchone()
        self.assertFalse(
            any(site_auth._user(row)[name] for name in site_auth._PERMISSIONS)
        )

    def test_permission_patch_rechecks_cached_administrator_and_active_session(self):
        path = AUTH + f"users/{self.b}"
        cached = dict(self.alice, role="admin")
        with patch.object(site_auth, "current_user", return_value=cached):
            self.assertEqual(
                self.client.patch(path, json={"canDeletePost": True}).status_code, 403
            )
            self.db.execute("UPDATE site_users SET role='admin' WHERE id=%s", (self.a,))
            self.db.execute("DELETE FROM site_sessions WHERE user_id=%s", (self.a,))
            self.assertEqual(
                self.client.patch(path, json={"canDeletePost": True}).status_code, 401
            )
        self.assertFalse(
            self.device.get(AUTH + "session").json["user"]["canDeletePost"]
        )

    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.enterContext(
            patch.dict(
                os.environ,
                ARCHIVE_REQUIRE_LOGIN="1",
                ARCHIVE_PASSWORD="",
                ARCHIVE_API_SOCKET="",
            )
        )
        self.enterContext(
            patch.object(site_auth, "connect", return_value=nullcontext(self.db))
        )
        self.enterContext(
            patch.object(api, "connect", return_value=nullcontext(self.db))
        )
        self.client = api.app.test_client()
        self.device = api.app.test_client()
        self.alice = self.client.post(
            AUTH + "register", json=CREDS, headers={VIEWER: "0"}
        ).json["user"]
        self.bob = self.device.post(AUTH + "register", json=OTHER).json["user"]
        self.a, self.b = self.alice["id"], self.bob["id"]

    def post(self, route, actor, data):
        return self.client.post(AUTH + route, headers={VIEWER: str(actor)}, json=data)

    def accounts(self, actor, client=None):
        response = (client or self.client).get(
            AUTH + "accounts", headers={VIEWER: str(actor)}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["currentId"], actor)
        for item in response.json["accounts"]:
            self.assertEqual(set(item), {"id", "username", "role"})
        return [item["id"] for item in response.json["accounts"]]

    def test_credentials_and_switches_are_scoped_to_one_browser(self):
        self.assertEqual(self.accounts(self.a), [self.a])
        self.assertEqual(self.post("switch", self.a, {"id": self.b}).status_code, 404)
        self.assertEqual(
            self.post(
                "add", self.a, dict(OTHER, password="wrong passphrase")
            ).status_code,
            401,
        )
        self.assertEqual(self.accounts(self.a), [self.a])
        prior = self.client.get_cookie(COOKIE).value
        self.assertEqual(self.post("add", self.a, OTHER).json, {"user": self.bob})
        self.assertEqual(self.accounts(self.b), [self.b, self.a])
        self.assertEqual(self.accounts(self.b, self.device), [self.b])
        self.assertEqual(self.post("add", self.b, CREDS).status_code, 409)
        self.assertEqual(
            self.post("switch", self.b, {"id": self.a}).json, {"user": self.alice}
        )
        self.assertTrue(self.client.get_cookie(COOKIE).http_only)
        self.assertNotEqual(self.client.get_cookie(COOKIE).value, prior)
        replay = api.app.test_client()
        replay.set_cookie(COOKIE, prior)
        self.assertIsNone(replay.get(AUTH + "session").json["user"])
        self.assertEqual(self.post("remove", self.a, {"id": self.a}).status_code, 400)
        removed = self.post("remove", self.a, {"id": self.b})
        self.assertEqual([r["id"] for r in removed.json["accounts"]], [self.a])
        self.assertEqual(self.post("switch", self.a, {"id": self.b}).status_code, 404)
        self.assertEqual(self.accounts(self.b, self.device), [self.b])

    def test_logout_rotates_to_an_existing_session_without_extending_expiration(self):
        expiry = self.db.execute(
            "SELECT expires_at FROM site_sessions WHERE user_id=%s", (self.a,)
        ).fetchone()
        self.assertEqual(self.post("add", self.a, OTHER).status_code, 200)
        old = self.client.get_cookie(COOKIE).value
        self.assertEqual(self.post("logout", self.b, {}).json, {"user": self.alice})
        self.assertNotEqual(self.client.get_cookie(COOKIE).value, old)
        self.assertEqual(self.accounts(self.a), [self.a])
        self.assertEqual(
            self.db.execute(
                "SELECT expires_at FROM site_sessions WHERE user_id=%s", (self.a,)
            ).fetchone(),
            expiry,
        )
        self.assertEqual(self.post("logout", self.a, {}).json, {"user": None})
        self.assertIsNone(self.client.get_cookie(COOKIE))
        self.assertEqual(self.accounts(self.b, self.device), [self.b])

    def test_expired_or_revoked_accounts_cannot_be_reactivated(self):
        self.assertEqual(self.post("add", self.a, OTHER).status_code, 200)
        self.db.execute(
            "UPDATE site_sessions SET expires_at=now() WHERE user_id=%s", (self.a,)
        )
        self.assertEqual(self.accounts(self.b), [self.b])
        self.assertEqual(self.post("switch", self.b, {"id": self.a}).status_code, 404)
        self.assertEqual(self.post("add", self.b, CREDS).status_code, 200)
        self.db.execute("DELETE FROM site_sessions WHERE user_id=%s", (self.b,))
        self.assertEqual(self.post("switch", self.a, {"id": self.b}).status_code, 404)
        self.assertEqual(self.post("logout", self.a, {}).json, {"user": None})

    def test_stale_pages_cannot_read_write_or_replace_another_identity(self):
        self.assertEqual(self.client.post(AUTH + "add", json=OTHER).status_code, 400)
        self.assertEqual(self.client.get(AUTH + "accounts").status_code, 400)
        self.assertEqual(self.post("add", self.a, OTHER).status_code, 200)
        for response in (
            self.client.post(AUTH + "login", json=CREDS),
            self.client.post(AUTH + "register", json=CREDS, headers={VIEWER: "0"}),
            self.client.get("/api/mine", headers={VIEWER: str(self.a)}),
            self.client.get("/api/media/71?viewer=" + str(self.a)),
            self.client.get("/api/personal/media/11/88/0?viewer=" + str(self.a)),
            self.client.get(
                f"/api/media/71?viewer={self.a}", headers={VIEWER: str(self.b)}
            ),
            self.client.post(
                "/api/personal/bindings",
                json={"handle": "example"},
                headers={VIEWER: str(self.a)},
            ),
            self.post("logout", self.a, {}),
            self.post("switch", self.a, {"id": self.a}),
            self.post("remove", self.a, {"id": self.a}),
        ):
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json["code"], "account_changed")
            self.assertNotIn("Set-Cookie", response.headers)
        self.assertIsNone(self.db.execute("SELECT 1 FROM site_bindings").fetchone())
        self.assertEqual(self.accounts(self.b), [self.b, self.a])
        self.assertEqual(
            self.client.get("/api/mine", headers={VIEWER: str(self.b)}).status_code, 200
        )
        self.assertEqual(self.client.get("/api/mine").status_code, 200)
        self.assertEqual(
            self.client.get(f"/api/media/71?viewer={self.b}").status_code, 404
        )

    def test_only_five_validated_accounts_and_no_untrusted_ids(self):
        actor = self.a
        for i in range(5):
            creds = dict(CREDS, username=f"fixture_{i}")
            created = api.app.test_client().post(AUTH + "register", json=creds)
            self.assertEqual(created.status_code, 201)
            result = self.post("add", actor, creds)
            if i == 4:
                self.assertEqual(result.status_code, 409)
            else:
                self.assertEqual(result.status_code, 200)
                actor = result.json["user"]["id"]
        self.assertEqual(len(self.accounts(actor)), 5)
        for name in ("switch", "remove"):
            for value in (True, -1, 2**63, str(self.a), None):
                self.assertEqual(self.post(name, actor, {"id": value}).status_code, 400)
        self.assertEqual(
            self.post("add", actor, dict(OTHER, role="admin")).status_code, 400
        )
