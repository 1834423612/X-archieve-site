"""One-off controls use the existing administrator session and server-chosen source."""

import os
import tempfile
from contextlib import contextmanager
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from test_private_fx import ORIGIN, site_admin

from worker import private_fx, public_once, site_auth, sources
from worker.api import app
from worker.database import connect


class CaptureOnce(TestCase):
    def setUp(self):
        db = self.db = connect()
        self.addCleanup(db.close)
        self.addCleanup(db.rollback)
        db.execute("INSERT INTO targets(handle,source) VALUES ('alpha','fxembed')")

        @contextmanager
        def transaction():
            with db.transaction():
                yield db

        self.enterContext(patch.dict(os.environ, ARCHIVE_REQUIRE_LOGIN="1", ARCHIVE_PASSWORD=""))
        for module in (site_auth, private_fx, public_once):
            self.enterContext(patch.object(module, "connect", transaction))
        self.enterContext(patch("worker.api.connect", transaction))
        self.client = app.test_client()
        self.admin = site_admin(db, self.client)
        self.headers = {**ORIGIN, "X-Archive-User": str(self.admin)}
        self.path = "/api/targets/alpha/once"
        self.data = {"section": "profile", "confirm": True}

    def post(self, data):
        return self.client.post(self.path, headers=self.headers, json=data)

    def unbound_private_profile(self):
        self.db.execute("""INSERT INTO jobs(job_type,dedupe_key,payload,state,last_error_code)
             VALUES ('timeline','alpha','{"handle":"alpha","source":"fxembed"}','paused','profile_protected')""")
        self.assertTrue(self.client.get(self.path).json["needsProfile"])
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(private_fx, "STATE", root))
        self.enterContext(patch.object(private_fx, "session_tag", return_value="mock"))
        private_fx.initialize()
        return {
            "id": "41",
            "screen_name": "alpha",
            "name": "Test",
            "protected": True,
            "location": "Here",
            "joined": "Tue Mar 21 20:50:14 +0000 2006",
        }

    def test_initial_private_profile_does_not_bind_a_recycled_handle(self):
        user = self.unbound_private_profile()
        with patch.object(private_fx, "launch", return_value={"code": 200, "user": user}) as run:
            result = self.client.post(
                "/api/private-fx/once",
                headers=self.headers,
                json={**self.data, "handle": "alpha", "authorId": "42"},
            )
            self.assertEqual(result.status_code, 409, result.json)
            run.assert_called_once_with({"kind": "profile", "target": "alpha"})
        self.assertTrue(self.client.get(self.path).json["needsProfile"])
        self.assertFalse(self.db.execute("SELECT FROM current_authors WHERE id='41'").fetchall())

    def test_protected_profile_is_bound_then_readable_through_account_api(self):
        user = self.unbound_private_profile()
        with patch.object(private_fx, "launch", return_value={"code": 200, "user": user}) as run:
            result = self.client.post(
                "/api/private-fx/once",
                headers=self.headers,
                json={**self.data, "handle": "alpha", "authorId": "41"},
            )
            self.assertEqual(result.status_code, 200, result.json)
            run.assert_called_once_with({"kind": "profile", "target": "alpha"})
        self.assertFalse(self.client.get(self.path).json["needsProfile"])
        profile = self.client.get("/api/accounts/41").json["account"]["profile"]
        self.assertEqual(profile["location"], "Here")
        self.assertTrue(profile["joined"].startswith("2006-03-21"))

    def test_public_profile_reaches_reader_without_waiting_for_a_post(self):
        user = {
            "id": "41",
            "screen_name": "alpha",
            "name": "Test",
            "location": "Here",
            "joined": "Tue Mar 21 20:50:14 +0000 2006",
        }
        with patch.object(sources, "refresh_profile", return_value=user) as run:
            response = self.post(self.data)
            self.assertEqual(response.status_code, 200, response.json)
            run.assert_called_once_with("alpha", None)
        profile = self.client.get("/api/accounts/41").json["account"]["profile"]
        self.assertEqual(profile["location"], "Here")
        self.assertTrue(profile["joined"].startswith("2006-03-21"))
        self.assertFalse(self.db.execute("SELECT 1 FROM jobs").fetchall())

    def test_admin_selects_a_single_source_without_creating_a_sync_job(self):
        self.assertEqual(self.client.get(self.path).json["mode"], "public")
        with patch("worker.public_once.execute") as run:
            for key in ("profile", "statuses", "replies", "reposts", "articles", "media"):
                run.return_value = {"section": key, "saved": 0}
                self.assertEqual(self.post({**self.data, "section": key}).json["section"], key)
                self.assertEqual(run.call_args.args, ("alpha", key))
            self.assertEqual(run.call_count, 6)
            self.assertTrue(callable(run.call_args.kwargs["authorize"]))
        self.assertFalse(self.db.execute("SELECT FROM jobs").fetchall())

    def test_invalid_options_and_non_admin_are_refused_before_fetch(self):
        for changes in (
            {"confirm": 1},
            {"section": ["all"]},
            {"section": "all"},
            {"source": "private"},
            {"cursor": "bogus"},
            {"authorId": 13},
        ):
            self.assertEqual(self.post({**self.data, **changes}).status_code, 400)
        self.db.execute("UPDATE site_users SET role='user' WHERE id=%s", (self.admin,))
        self.assertEqual(self.post(self.data).status_code, 403)
        self.assertEqual(self.client.get(self.path).status_code, 403)
        self.assertEqual(
            self.client.post(
                "/api/private-fx/once", headers=self.headers, json={**self.data, "handle": "alpha"}
            ).status_code,
            403,
        )

    def test_private_confirmation_cannot_be_substituted_by_public_or_cross_origin(self):
        self.db.execute("""INSERT INTO jobs(job_type,dedupe_key,payload,state,last_error_code)
             VALUES ('timeline','alpha','{"handle":"alpha","source":"fxembed"}','paused','profile_protected')""")
        with patch("worker.public_once.execute") as public, patch("worker.private_manual.execute") as private:
            self.assertEqual(self.client.get(self.path).json["mode"], "private")
            self.assertEqual(self.post(self.data).status_code, 409)
            public.assert_not_called()
            self.path = "/api/private-fx/once"
            data = {**self.data, "handle": "alpha"}
            self.assertEqual(self.client.post(self.path, json=data, headers=ORIGIN).status_code, 400)
            self.assertEqual(
                self.client.post(
                    self.path, json=data, headers={**self.headers, "Origin": "https://elsewhere.example"}
                ).status_code,
                403,
            )
            self.assertEqual(self.post({**data, "confirm": False}).status_code, 400)
            private.assert_not_called()
            private.return_value = {"section": "profile", "saved": 0}
            self.assertEqual(self.post(data).status_code, 200)
            private.assert_called_once_with(
                "alpha", "profile", confirm=True, reviewed_at=None, expected_uid=None
            )

    def test_no_automatic_retry_or_provider_error_leak(self):
        with patch("worker.public_once.execute", side_effect=sources.SourceError("private-token")) as run:
            response = self.post(self.data)
            self.assertEqual(response.status_code, 502)
            self.assertNotIn("private-token", response.text)
            self.assertEqual(run.call_count, 1)
        self.assertFalse(self.db.execute("SELECT FROM jobs").fetchall())
