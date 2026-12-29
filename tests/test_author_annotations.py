import os
import tempfile
import zipfile
from contextlib import nullcontext
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from worker import api, backup, ingest
from worker.database import connect


class AuthorAnnotationsTest(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        for module in ("api", "site_auth"):
            self.enterContext(patch(f"worker.{module}.connect", return_value=nullcontext(self.db)))
        self.enterContext(patch.dict(os.environ, ARCHIVE_REQUIRE_LOGIN="1", ARCHIVE_PASSWORD=""))
        self.viewer = self.enterContext(patch("worker.site_auth.current_user"))
        self.client = api.app.test_client()
        self.owners = {}
        for name in ("alice", "bob", "administrator"):
            role = "admin" if name == "administrator" else "user"
            uid = self.db.execute(
                """INSERT INTO site_users(username,password_hash,role) VALUES (%s,'unused',%s)
                   RETURNING id""", (name, role)
            ).fetchone()["id"]
            self.owners[name] = {"id": uid, "username": name, "role": role}
            self.db.execute(
                "INSERT INTO site_links(owner_id,kind,target,x_uid) VALUES (%s,'handle','writer','42')",
                (uid,),
            )
        self.snapshot("原名", "简介")
        self.switch("alice")

    def switch(self, name):
        self.db.execute("SET LOCAL search_path=xarchive,public")
        self.db.execute("SELECT set_config('xarchive.viewer','',true)")
        self.viewer.return_value = self.owners[name]

    def snapshot(self, name=None, bio=None, *, private=False, rid=None, handle="writer"):
        endpoint = "fxembed-session-profile" if private else "fxembed-v2-profile"
        rid = rid or ingest.observation(self.db, "fxembed", endpoint, "profile")
        author = ingest.clean_author({"id": "42", "handle": handle, "name": name, "bio": bio})
        ingest.upsert_author(self.db, author, rid, private=private)
        return rid

    def aliases(self):
        return self.client.get("/api/auth/session").json.get("authorAliases", {})

    def save(self, alias):
        return self.client.put("/api/accounts/42/alias", json={"alias": alias})

    def history(self, suffix=""):
        response = self.client.get("/api/accounts/42/history" + suffix)
        self.assertEqual(response.status_code, 200, response.json)
        return response.json

    def test_private_alias_stays_with_viewer_and_uid_even_after_handle_change(self):
        self.assertEqual(self.save("  私人备注 ").status_code, 200)
        self.assertEqual(self.aliases(), {"42": "私人备注"})
        self.assertEqual(self.save("私人备注").status_code, 200)
        self.switch("bob")
        self.assertEqual(self.aliases(), {})
        self.assertEqual(self.save("别名").status_code, 200)
        self.switch("administrator")
        self.assertEqual(self.aliases(), {})
        self.assertNotIn("私人备注", str(self.client.get("/api/accounts/42").json))
        self.snapshot("新名", handle="renamed")
        self.switch("alice")
        self.assertEqual(self.aliases(), {"42": "私人备注"})
        self.assertEqual(self.client.get("/api/accounts/42").json["account"]["name"], "新名")
        self.assertNotIn("私人备注", str(self.history()))
        self.assertEqual(self.save("").status_code, 200)
        self.assertEqual(self.aliases(), {})
        self.switch("bob")
        self.assertEqual(self.aliases(), {"42": "别名"})

    def test_visibility_and_input_are_rechecked(self):
        for value in [None, 6, {}, "x"*51, "a\nb", "a\u202eb"]:
            self.assertEqual(self.save(value).status_code, 400)
        self.assertEqual(self.client.put(
            "/api/accounts/42/alias", json={"alias": "hidden", "owner": 3}
        ).status_code, 400)
        self.assertEqual(self.save("备注").status_code, 200)
        self.db.execute("INSERT INTO protected_authors(user_id,handle) VALUES ('42','writer')")
        self.assertEqual(self.save("test").status_code, 404)
        self.assertEqual(self.client.get("/api/accounts/42/history").status_code, 404)
        self.assertEqual(self.aliases(), {})
        self.assertEqual(self.client.get("/api/accounts/17/history").status_code, 404)

    def test_post_search_matches_only_the_viewers_own_alias(self):
        ingest.ingest_page(self.db, {"posts": [{
            "id": "912", "text": "public text", "author": {"id": "42", "handle": "writer"}
        }]})
        self.assertEqual(self.save("Reader-One").status_code, 200)

        def matches():
            return [post["id"] for post in self.client.get("/api/feed?q=reader-one").json["posts"]]

        self.assertEqual(matches(), ["912"])
        self.switch("bob")
        self.assertEqual(matches(), [])
        self.switch("administrator")
        self.assertEqual(matches(), [])
        self.assertEqual(self.save("reader-one").status_code, 200)
        self.assertEqual(matches(), ["912"])

    def test_deduplicates_visible_changes_and_preserves_same_response_previous_values(self):
        self.snapshot("原名", "简介")
        rid = self.snapshot("新名")
        self.snapshot("新名", "新简介", rid=rid)
        self.snapshot("新名", "新简介", rid=rid)
        self.snapshot(bio="")
        self.snapshot("私密", "隐藏", private=True)
        self.assertEqual(
            [(r["name"], r["bio"]) for r in self.history()["versions"]],
            [("新名", ""), ("新名", "新简介"), ("新名", "简介"), ("原名", "简介")],
        )
        account = self.client.get("/api/accounts/42").json["account"]
        self.assertEqual((account["name"], account["bio"]), ("新名", ""))
        self.switch("administrator")
        self.assertEqual(self.history()["versions"][0]["name"], "私密")

    def test_pages_use_stable_versions_when_a_new_capture_arrives(self):
        for i in range(23):
            self.snapshot("作者"+str(i))
        result = self.history()
        self.assertEqual(len(result["versions"]), 20)
        self.snapshot("随后")
        old = self.history("?before=" + str(result["next"]))
        self.assertIsNone(old["next"])
        self.assertEqual([v["name"] for v in old["versions"]], ["作者2","作者1","作者0","原名"])

    def test_old_session_edits_cannot_become_public_after_restore(self):
        self.switch("administrator")
        rid = ingest.observation(self.db, "fxembed", "fxembed-session-profile", "profile")
        self.snapshot("私密旧名", "私密旧简介", rid=rid)
        self.snapshot("私密新名", "私密新简介", rid=rid)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "test.zip"
            backup.export_bundle(self.db, path)
            self.db.rollback()
            backup.restore_bundle(self.db, path, Path(directory))
        uid = self.db.execute(
            "INSERT INTO site_users(username,password_hash) VALUES ('reader','unused') RETURNING id"
        ).fetchone()["id"]
        self.db.execute(
            "INSERT INTO site_links(owner_id,kind,target,x_uid) VALUES (%s,'handle','writer','42')",
            (uid,),
        )
        self.viewer.return_value = {"id": uid, "username": "reader", "role": "user"}
        self.assertEqual([v["name"] for v in self.history()["versions"]], ["原名"])

    def test_logical_backup_preserves_changes_and_times_without_private_aliases(self):
        self.switch("administrator")
        self.assertEqual(self.save("private-annotation").status_code, 200)
        ingest.ingest_page(self.db, {"posts": [{
            "id": "823", "text": "archived", "author": {"id": "42", "name": "更新"}
        }]})
        rid = self.snapshot("再次更新")
        self.snapshot("最终", "新的简介", rid=rid)
        self.db.execute("UPDATE user_snapshots SET observed_at='2024-01-02' WHERE user_id='42'")
        prior = self.history()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "test.zip"
            backup.export_bundle(self.db, path)
            with zipfile.ZipFile(path) as archive:
                for file in archive.namelist():
                    self.assertNotIn(b"private-annotation", archive.read(file))
            self.db.rollback()
            backup.restore_bundle(self.db, path, Path(directory))
        self.assertEqual(prior, self.history())
