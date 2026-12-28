import os
from contextlib import nullcontext
from unittest import TestCase
from unittest.mock import patch

from worker import api, site_auth
from worker.database import connect

URL = "/api/auth/password"
OLD = "Old sample pass 111"
NEW = "新的 test pass 222 "
CHANGE = {"currentPassword": OLD, "newPassword": NEW}
CREDS = {"username": "member_test", "password": OLD}


class ChangePasswordTests(TestCase):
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
        self.client = api.app.test_client()
        registered = self.client.post("/api/auth/register", json=CREDS)
        self.assertEqual(registered.status_code, 201)
        self.uid = registered.json["user"]["id"]

    def test_change_revokes_only_this_members_sessions_and_replaces_password(self):
        second, other = api.app.test_client(), api.app.test_client()
        self.assertEqual(second.post("/api/auth/login", json=CREDS).status_code, 200)
        other_user = other.post(
            "/api/auth/register", json=dict(CREDS, username="other_member")
        ).json["user"]
        result = self.client.post(URL, json=CHANGE)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json, {"changed": True})
        self.assertIsNone(self.client.get_cookie("xarchive_session"))
        self.assertIsNone(second.get("/api/auth/session").json["user"])
        self.assertEqual(other.get("/api/auth/session").json["user"], other_user)
        self.assertIsNone(
            self.db.execute(
                "SELECT 1 FROM site_sessions WHERE user_id=%s", (self.uid,)
            ).fetchone()
        )
        self.assertEqual(
            self.client.post("/api/auth/login", json=CREDS).status_code, 401
        )
        fresh = self.client.post("/api/auth/login", json=dict(CREDS, password=NEW))
        self.assertEqual(fresh.json["user"]["id"], self.uid)

    def test_requires_login_old_password_and_valid_new_credentials(self):
        self.assertEqual(api.app.test_client().post(URL, json=CHANGE).status_code, 401)
        self.assertEqual(
            self.client.post(
                URL, json=CHANGE, headers={"Origin": "https://example.test"}
            ).status_code,
            403,
        )
        self.assertEqual(self.client.post(URL, data="{}").status_code, 415)
        self.assertEqual(
            self.client.post(
                URL, json=dict(CHANGE, newPassword="a" * 8300)
            ).status_code,
            413,
        )
        for bad in (
            [],
            {},
            {"newPassword": NEW},
            dict(CHANGE, userId=77),
            dict(CHANGE, currentPassword=None),
            dict(CHANGE, currentPassword="wrong existing password"),
            *(
                dict(CHANGE, newPassword=v)
                for v in (
                    None,
                    123,
                    "too short",
                    " " * 12,
                    "a" * 129,
                    "a" * 12 + "\ud800",
                )
            ),
        ):
            self.assertEqual(self.client.post(URL, json=bad).status_code, 400)
        self.assertEqual(
            self.client.get("/api/auth/session").json["user"]["id"], self.uid
        )
        self.db.execute("UPDATE site_users SET role='admin' WHERE id=%s", (self.uid,))
        self.assertEqual(self.client.post(URL, json=CHANGE).json, {"changed": True})

    def test_attempt_budget_is_shared_with_login(self):
        guest = api.app.test_client()
        with patch.object(site_auth, "check_password_hash", return_value=False):
            for _ in range(9):
                self.assertEqual(
                    guest.post("/api/auth/login", json=CREDS).status_code, 401
                )
            self.assertEqual(self.client.post(URL, json=CHANGE).status_code, 400)
        blocked = self.client.post(URL, json=CHANGE)
        self.assertEqual(blocked.status_code, 429)
        self.assertGreater(int(blocked.headers["Retry-After"]), 0)
        self.assertEqual(
            self.client.get("/api/auth/session").json["user"]["id"], self.uid
        )

    def test_session_revoked_during_hashing_cannot_change_password(self):
        hash_password = site_auth.generate_password_hash

        def revoke(*args, **kwargs):
            result = hash_password(*args, **kwargs)
            self.db.execute("DELETE FROM site_sessions WHERE user_id=%s", (self.uid,))
            return result

        with patch.object(site_auth, "generate_password_hash", side_effect=revoke):
            self.assertEqual(self.client.post(URL, json=CHANGE).status_code, 401)
        self.assertEqual(
            self.client.post("/api/auth/login", json=CREDS).status_code, 200
        )
