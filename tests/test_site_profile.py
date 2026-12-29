import os
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from PIL import Image

from worker import api, personal_imports, site_auth
from worker.database import connect
from worker.ingest import ingest_page
from worker.media import publish_file

AUTH = "/api/auth/"
PROFILE = AUTH + "profile"
VIEWER = "X-Archive-User"
ALICE = {"username": "profile_alice", "password": "site fixture pass 001"}
BOB = {"username": "profile_bob", "password": "site fixture pass 002"}


class SiteProfile(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.tmp = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(
            patch.dict(
                os.environ,
                ARCHIVE_REQUIRE_LOGIN="1",
                ARCHIVE_PASSWORD="",
                ARCHIVE_API_SOCKET="",
                ARCHIVE_MEDIA_ROOT=str(self.tmp / "media"),
                ARCHIVE_STORAGE="local",
                ARCHIVE_INTENT_DIR=str(self.tmp / "intent"),
            )
        )
        for module in (api, site_auth, personal_imports):
            self.enterContext(
                patch.object(module, "connect", return_value=nullcontext(self.db))
            )
        self.client = api.app.test_client()
        self.other = api.app.test_client()
        self.alice = self.client.post(AUTH + "register", json=ALICE).json["user"]
        self.bob = self.other.post(AUTH + "register", json=BOB).json["user"]
        self.a, self.b = self.alice["id"], self.bob["id"]
        self.headers = {VIEWER: str(self.a)}
        author = {
            "id": "121",
            "handle": "author",
            "name": "Archived writer",
            "avatar": "https://pbs.twimg.com/profile_images/test.png",
        }
        ingest_page(
            self.db, {"posts": [{"id": "122", "author": author, "text": "sample"}]}
        )
        self.vid = self.db.execute(
            "SELECT variant_id FROM profile_assets JOIN media_variants USING(slot_id) WHERE user_id='121'"
        ).fetchone()["variant_id"]
        self.db.execute(
            "INSERT INTO targets(handle,source,user_id) VALUES ('author','fxembed','121')"
        )

    def verify_avatar(self):
        path = self.tmp / "pic.png"
        Image.new("RGB", (3, 3)).save(path)
        publish_file(self.db, self.vid, path)

    def bind(self):
        self.db.execute(
            "UPDATE site_users SET can_capture_account=true WHERE id=%s", (self.a,)
        )
        response = self.client.post("/api/personal/bindings", json={"handle": "author"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["items"][0]["state"], "approved")

    def imported(self, client, uid, name):
        response = client.post(
            "/api/personal/import",
            json={
                "uid": uid,
                "handle": "local",
                "name": name,
                "entries": [],
            },
        )
        self.assertEqual(response.status_code, 200)

    def profile(self, client=None):
        return (
            (client or self.client).get(AUTH + "session").json["user"].get("xProfile")
        )

    def save(self, **payload):
        return self.client.patch(PROFILE, headers=self.headers, json=payload)

    def test_unlink_keeps_archives_and_saved_profiles_until_explicit_selection(self):
        self.bind()
        self.verify_avatar()
        self.imported(self.client, "356", "My export")
        self.assertEqual(self.save(selectedUid="121").status_code, 200)
        result = self.save(unlink=True)
        self.assertEqual(result.status_code, 200)
        self.assertIsNone(result.json["xProfile"])
        self.assertIsNone(result.json["selectedUid"])
        self.assertCountEqual(
            [p["uid"] for p in result.json["profiles"]], ["121", "356"]
        )
        self.assertIsNone(self.profile())
        with self.db.transaction(force_rollback=True):
            self.assertEqual(
                self.client.head(f"/api/media/{self.vid}").status_code, 200
            )
        saved = self.client.get("/api/personal/bindings").json["items"]
        self.assertEqual((saved[0]["state"], saved[0]["uid"]), ("approved", "121"))
        self.imported(self.client, "999", "Later import")
        self.assertIsNone(self.profile())
        self.assertIsNone(self.save(showAvatar=False).json["xProfile"])
        self.assertEqual(self.save(selectedUid="356").json["xProfile"]["uid"], "356")
        self.assertEqual(self.save(selectedUid="121").json["xProfile"]["uid"], "121")
        self.assertIsNone(self.profile()["avatar"])
        self.assertEqual(self.save(unlink=True).status_code, 200)
        self.assertEqual(self.save(selectedUid=None).json["xProfile"]["uid"], "999")

    def test_admin_identity_uses_only_active_visible_archive_profiles(self):
        self.bind()
        self.verify_avatar()
        self.db.execute("UPDATE site_users SET role='admin' WHERE id=%s", (self.b,))
        directory = AUTH + "users"
        detail = directory + "/" + str(self.a)

        def check(expected):
            users = self.other.get(directory).json["users"]
            member = next(user for user in users if user["id"] == self.a)
            self.assertEqual(member.get("xProfile"), expected)
            self.assertEqual(
                self.other.get(detail).json["user"].get("xProfile"), expected
            )

        self.assertEqual(self.client.get(directory).status_code, 403)
        check(self.profile())
        self.save(showAvatar=False)
        check({**self.profile(), "avatar": None})
        self.imported(self.client, "624", "Only for Alice")
        check(None)
        self.save(selectedUid="121")
        check(self.profile())
        self.db.execute(
            "INSERT INTO protected_authors(user_id,handle) VALUES ('121','author')"
        )
        check(None)
        self.db.execute(
            "UPDATE site_users SET can_view_protected=true WHERE id=%s", (self.a,)
        )
        check(self.profile())
        self.assertEqual(self.save(unlink=True).status_code, 200)
        check(None)

    def test_switch_between_approved_accounts_without_reapproval_or_fallback(self):
        self.bind()
        author = {"id": "541", "handle": "other", "name": "Other writer"}
        ingest_page(
            self.db, {"posts": [{"id": "542", "author": author, "text": "other"}]}
        )
        self.db.execute(
            "INSERT INTO targets(handle,source,user_id) VALUES ('other','fxembed','541')"
        )
        bindings = "/api/personal/bindings"
        self.assertEqual(
            self.client.post(bindings, json={"handle": "other"}).status_code, 200
        )
        self.db.execute(
            "UPDATE site_users SET can_capture_account=false WHERE id=%s", (self.a,)
        )
        self.assertEqual(
            self.save(selectedUid="541").json["xProfile"]["name"], "Other writer"
        )
        self.assertEqual(
            self.save(selectedUid="121").json["xProfile"]["name"], "Archived writer"
        )
        self.db.execute(
            "INSERT INTO protected_authors(user_id,handle) VALUES ('121','author')"
        )
        self.assertIsNone(self.profile())
        self.assertIsNone(self.client.get(PROFILE).json["xProfile"])
        self.assertEqual(self.save(selectedUid="121").status_code, 400)
        self.assertEqual(self.save(selectedUid="541").json["xProfile"]["uid"], "541")
        self.save(unlink=True)
        duplicate = self.client.post(bindings, json={"handle": "other"}).json
        self.assertIn("已保存", duplicate["message"])
        self.assertEqual(
            [i["state"] for i in duplicate["items"]], ["approved", "approved"]
        )
        self.assertIsNone(self.profile())

    def test_only_approved_visible_bindings_show_a_verified_archive_avatar(self):
        self.assertIsNone(self.profile())
        self.assertEqual(
            self.client.post(
                "/api/personal/bindings", json={"handle": "author"}
            ).status_code,
            200,
        )
        self.assertIsNone(self.profile())
        self.bind()
        expected = {
            "uid": "121",
            "handle": "author",
            "name": "Archived writer",
            "source": "binding",
            "avatar": None,
        }
        self.assertEqual(self.profile(), expected)
        self.verify_avatar()
        expected["avatar"] = "/api/media/" + str(self.vid)
        self.assertEqual(self.profile(), expected)
        self.assertIsNone(self.profile(self.other))
        with self.db.transaction(force_rollback=True):
            self.assertEqual(self.client.head(expected["avatar"]).status_code, 200)
        with self.db.transaction(force_rollback=True):
            self.assertEqual(self.other.head(expected["avatar"]).status_code, 404)
        self.db.execute(
            "INSERT INTO protected_authors(user_id,handle) VALUES ('121','author')"
        )
        self.assertIsNone(self.profile())
        self.assertEqual(self.client.get(PROFILE).json["profiles"], [])
        with self.db.transaction(force_rollback=True):
            self.assertEqual(self.client.head(expected["avatar"]).status_code, 404)
        self.db.execute(
            "UPDATE site_users SET can_view_protected=true WHERE id=%s", (self.a,)
        )
        self.assertEqual(self.profile(), expected)
        self.db.execute(
            "UPDATE site_users SET can_view_protected=false WHERE id=%s", (self.a,)
        )
        self.assertIsNone(self.profile())

    def test_multiple_sources_pin_auto_and_avatar_preference(self):
        self.bind()
        self.verify_avatar()
        self.imported(self.client, "356", "New import")
        self.assertEqual(self.profile()["name"], "New import")
        self.assertIsNone(self.profile()["avatar"])
        selected = self.save(selectedUid="121", showAvatar=False)
        self.assertEqual(selected.status_code, 200)
        self.assertEqual(selected.json["selectedUid"], "121")
        self.assertFalse(selected.json["showAvatar"])
        self.assertIsNone(selected.json["xProfile"]["avatar"])
        self.assertEqual(self.profile()["name"], "Archived writer")
        self.assertIsNone(self.profile()["avatar"])
        self.imported(self.client, "999", "Most recent")
        self.assertEqual(self.profile()["uid"], "121")
        self.assertEqual(
            self.save(showAvatar=True).json["xProfile"]["avatar"],
            "/api/media/" + str(self.vid),
        )
        self.assertEqual(
            self.save(selectedUid=None).json["xProfile"]["name"], "Most recent"
        )
        self.assertEqual(len(self.client.get(PROFILE).json["profiles"]), 3)
        self.assertEqual(self.other.get(PROFILE).json["profiles"], [])

    def test_no_avatar_access_from_matching_import_and_no_cross_user_profile(self):
        self.bind()
        self.verify_avatar()
        self.imported(self.other, "121", "Only for Bob")
        self.assertEqual(self.profile(self.other)["name"], "Only for Bob")
        self.assertIsNone(self.profile(self.other)["avatar"])
        self.assertEqual(self.profile()["name"], "Archived writer")
        self.imported(self.client, "121", "Account alias")
        self.assertEqual(len(self.client.get(PROFILE).json["profiles"]), 1)
        self.assertEqual(self.profile()["name"], "Archived writer")
        self.db.execute(
            "INSERT INTO site_hidden_media(owner_id,variant_id) VALUES (%s,%s)",
            (self.a, self.vid),
        )
        self.assertIsNone(self.profile()["avatar"])
        self.db.execute(
            "UPDATE site_bindings SET state='declined' WHERE owner_id=%s", (self.a,)
        )
        self.assertEqual(self.profile()["source"], "import")
        self.assertIsNone(self.profile()["avatar"])

    def test_device_list_only_resolves_nicknames_for_parked_accounts(self):
        self.bind()
        self.verify_avatar()
        self.imported(self.other, "333", "Private import")
        self.assertEqual(
            self.client.post(AUTH + "add", headers=self.headers, json=BOB).status_code,
            200,
        )
        result = self.client.get(AUTH + "accounts", headers={VIEWER: str(self.b)}).json
        active, parked = result["accounts"]
        self.assertEqual(active["xProfile"]["name"], "Private import")
        self.assertEqual(parked["xProfile"], {"name": "Archived writer"})
        self.assertEqual(
            self.client.patch(
                PROFILE, headers=self.headers, json={"showAvatar": False}
            ).status_code,
            409,
        )
        self.assertTrue(self.other.get(PROFILE).json["showAvatar"])
        self.assertEqual(
            self.other.get(AUTH + "accounts", headers={VIEWER: str(self.b)}).json[
                "accounts"
            ],
            [active],
        )

    def test_settings_reject_invisible_or_untrusted_profiles(self):
        self.assertEqual(api.app.test_client().get(PROFILE).status_code, 401)
        self.assertEqual(
            self.client.patch(PROFILE, json={"showAvatar": False}).status_code, 400
        )
        for invalid in (
            {},
            {"showAvatar": 1},
            {"selectedUid": 123},
            {"selectedUid": "999"},
            {"unlink": False},
            {"unlink": 1},
            {"unlink": True, "selectedUid": "121"},
            {"unlink": True, "ownerId": self.b},
            {"avatar": "https://example.org/u"},
            {"ownerId": self.b},
        ):
            self.assertEqual(self.save(**invalid).status_code, 400)
        self.assertEqual(
            self.client.get(PROFILE).json,
            {"selectedUid": None, "showAvatar": True, "profiles": [], "xProfile": None},
        )
