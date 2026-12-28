import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import TestCase
from unittest.mock import patch

from worker import api, site_auth
from worker.database import connect


class SiteRoleTests(TestCase):
    def setUp(self):
        # The concurrency test needs separate committed transactions.
        with connect() as db:
            self.assertTrue(
                db.info.dbname.startswith(("xarchive_test_", "xarchive_checks_"))
            )
        self.enterContext(
            patch.dict(
                os.environ,
                ARCHIVE_REQUIRE_LOGIN="1",
                ARCHIVE_PASSWORD="",
                ARCHIVE_API_SOCKET="",
            )
        )
        self.enterContext(patch.object(site_auth, "_limit_attempts", return_value=None))
        self.credentials = {
            "username": "role_member",
            "password": "test-only-passphrase",
        }
        self.actor = api.app.test_client()
        self.member = api.app.test_client()
        self.admin = self.create(self.actor, "role_admin")
        self.user = self.create(self.member, self.credentials["username"])
        with connect() as db:
            db.execute(
                "UPDATE site_users SET role='admin' WHERE id=%s", (self.admin["id"],)
            )
            db.execute(
                "UPDATE site_users SET can_capture_post=true WHERE id=%s",
                (self.user["id"],),
            )
        self.path = self.url(self.user)
        self.payload = self.change(self.admin, self.user, "admin")

    @staticmethod
    def url(user):
        return f"/api/auth/users/{user['id']}/role"

    @staticmethod
    def change(actor, target, role):
        return {"adminId": actor["id"], "username": target["username"], "role": role}

    def create(self, client, name):
        response = client.post(
            "/api/auth/register", json=dict(self.credentials, username=name)
        )
        self.assertEqual(response.status_code, 201)
        user = response.json["user"]
        self.addCleanup(self.remove, user["id"])
        return user

    @staticmethod
    def remove(uid):
        with connect() as db:
            db.execute("DELETE FROM site_users WHERE id=%s", (uid,))

    def test_only_admin_may_change_another_verified_target(self):
        self.assertEqual(
            api.app.test_client().patch(self.path, json=self.payload).status_code, 401
        )
        self.assertEqual(
            self.member.patch(self.path, json=self.payload).status_code, 403
        )
        self.assertEqual(
            self.actor.patch(
                self.path,
                json=self.payload,
                headers={"Origin": "https://elsewhere.invalid"},
            ).status_code,
            403,
        )
        for invalid in (
            {},
            {"role": "admin"},
            dict(self.payload, role="owner"),
            dict(self.payload, role=[]),
            dict(self.payload, adminId=True),
            dict(self.payload, canDeletePost=True),
            dict(self.payload, username=None),
        ):
            self.assertEqual(self.actor.patch(self.path, json=invalid).status_code, 400)
        for stale in (
            dict(self.payload, adminId=self.user["id"]),
            dict(self.payload, username="other_user"),
            dict(self.payload, role="user"),
        ):
            self.assertEqual(self.actor.patch(self.path, json=stale).status_code, 409)
        own = self.change(self.admin, self.admin, "user")
        self.assertEqual(
            self.actor.patch(self.url(self.admin), json=own).status_code, 409
        )
        self.assertEqual(
            self.actor.patch("/api/auth/users/0/role", json=self.payload).status_code,
            404,
        )
        self.assertEqual(
            self.actor.get("/api/auth/session").json["user"]["role"], "admin"
        )
        self.assertEqual(
            self.member.get("/api/auth/session").json["user"]["role"], "user"
        )

    def test_role_roundtrip_preserves_individual_grants_and_revokes_only_target_sessions(
        self,
    ):
        second_device = api.app.test_client()
        self.assertEqual(
            second_device.post("/api/auth/login", json=self.credentials).status_code,
            200,
        )
        with connect() as db:
            db.execute(
                "INSERT INTO site_bindings(owner_id,handle,state) VALUES (%s,'demo','pending')",
                (self.user["id"],),
            )
        before = self.member.get("/api/auth/session").json["user"]
        elevated = self.actor.patch(self.path, json=self.payload)
        self.assertEqual(elevated.status_code, 200)
        self.assertEqual(elevated.json["user"]["role"], "admin")
        self.assertTrue(all(elevated.json["user"][k] for k in site_auth._PERMISSIONS))
        self.assertIsNone(self.member.get("/api/auth/session").json["user"])
        self.assertIsNone(second_device.get("/api/auth/session").json["user"])
        self.assertEqual(
            self.actor.get("/api/auth/session").json["user"]["role"], "admin"
        )
        self.assertEqual(
            self.member.post("/api/auth/login", json=self.credentials).status_code, 200
        )
        self.assertEqual(
            self.actor.patch(self.path, json=self.payload).status_code, 409
        )
        self.assertEqual(
            self.member.get("/api/auth/session").json["user"]["role"], "admin"
        )
        restored = self.actor.patch(self.path, json=dict(self.payload, role="user"))
        self.assertEqual(restored.json, {"user": before})
        self.assertIsNone(self.member.get("/api/auth/session").json["user"])
        self.assertEqual(
            self.member.post("/api/auth/login", json=self.credentials).json["user"],
            before,
        )
        self.assertEqual(self.member.get("/api/auth/users").status_code, 403)
        detail = self.actor.get(self.path.removesuffix("/role")).json
        self.assertEqual(detail["bindings"][0]["handle"], "demo")

    def test_parked_account_cannot_acquire_admin_rights_via_a_browser_switch(self):
        owner_header = {"X-Archive-User": str(self.admin["id"])}
        member_header = {"X-Archive-User": str(self.user["id"])}
        added = self.actor.post(
            "/api/auth/add", headers=owner_header, json=self.credentials
        )
        self.assertEqual(added.status_code, 200)
        switched = self.actor.post(
            "/api/auth/switch", headers=member_header, json={"id": self.admin["id"]}
        )
        self.assertEqual(switched.status_code, 200)
        elevated = self.actor.patch(self.path, json=self.payload, headers=owner_header)
        self.assertEqual(elevated.status_code, 200)
        stale = self.actor.post(
            "/api/auth/switch", headers=owner_header, json={"id": self.user["id"]}
        )
        self.assertEqual(stale.status_code, 404)
        self.assertEqual(
            self.actor.get("/api/auth/session").json["user"]["id"], self.admin["id"]
        )

    def test_legacy_admin_grants_do_not_leak_into_a_demoted_user(self):
        with connect() as db:
            # Initial setup used to persist all five administrator privileges.
            db.execute(
                """UPDATE site_users SET role='admin',can_capture_account=true,
                   can_capture_post=true,can_delete_post=true,can_delete_media=true,
                   can_view_protected=true WHERE id=%s""",
                (self.admin["id"],),
            )
            script = site_auth.ROOT / "db/068_site_role_grants.sql"
            db.execute(script.read_text())
        self.assertTrue(
            self.actor.get("/api/auth/session").json["user"]["canDeleteMedia"]
        )
        self.assertTrue(
            self.member.get("/api/auth/session").json["user"]["canCapturePost"]
        )
        self.assertEqual(
            self.actor.patch(self.path, json=self.payload).status_code, 200
        )
        self.member.post("/api/auth/login", json=self.credentials)
        result = self.member.patch(
            self.url(self.admin), json=self.change(self.user, self.admin, "user")
        )
        self.assertEqual(result.status_code, 200)
        self.assertFalse(any(result.json["user"][k] for k in site_auth._PERMISSIONS))

    def test_two_admins_cannot_demote_each_other_concurrently(self):
        with connect() as db:
            db.execute(
                "UPDATE site_users SET role='admin' WHERE id=%s", (self.user["id"],)
            )
        barrier = Barrier(2, timeout=8)
        current_user = site_auth.current_user

        def both_authenticated():
            viewer = current_user()
            barrier.wait()
            return viewer

        def demote(client, actor, target):
            result = client.patch(
                self.url(target), json=self.change(actor, target, "user")
            )
            return result.status_code

        with (
            patch.object(site_auth, "current_user", side_effect=both_authenticated),
            ThreadPoolExecutor(2) as pool,
        ):
            first = pool.submit(demote, self.actor, self.admin, self.user)
            second = pool.submit(demote, self.member, self.user, self.admin)
            results = [first.result(timeout=12), second.result(timeout=12)]
        self.assertEqual(results.count(200), 1)
        self.assertTrue(set(results) <= {200, 401, 403})
        with connect() as db:
            count = db.execute(
                "SELECT count(*) n FROM site_users WHERE role='admin' AND id IN (%s,%s)",
                (self.admin["id"], self.user["id"]),
            ).fetchone()["n"]
        self.assertEqual(count, 1)
