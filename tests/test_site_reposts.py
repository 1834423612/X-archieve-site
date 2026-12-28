"""A protected repost snapshot belongs only to the account that posted it."""

import os
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from PIL import Image

from worker import api, site_auth
from worker.database import connect
from worker.ingest import ingest_page
from worker.media import publish_file

OUTER = {"id": "871001", "handle": "outer_rp"}
INNER = {"id": "871002", "handle": "inner_rp"}
WRAPPER = "871011"
ORIGINAL = "871012"


class SiteReposts(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(
            patch.dict(
                os.environ,
                ARCHIVE_REQUIRE_LOGIN="1",
                ARCHIVE_STORAGE="local",
                ARCHIVE_PASSWORD="",
                ARCHIVE_API_SOCKET="",
                ARCHIVE_MEDIA_ROOT=str(root / "media"),
                ARCHIVE_INTENT_DIR=str(root / "intents"),
            )
        )
        self.enterContext(patch.object(api, "connect", return_value=nullcontext(self.db)))
        self.viewer = self.db.execute(
            """INSERT INTO site_users(username,password_hash,can_view_protected)
               VALUES ('reader_rp','fixture',true) RETURNING id,role"""
        ).fetchone()
        self.enterContext(patch.object(site_auth, "current_user", return_value=self.viewer))
        self.client = api.app.test_client()
        self.wrapper = {
            "id": WRAPPER,
            "eventId": WRAPPER,
            "kind": "repost",
            "owner": OUTER,
            "author": OUTER,
            "text": "Reposted snapshot",
            "media": [{"kind": "image", "url": "https://pbs.twimg.com/media/fixture.png"}],
        }
        self.original = {"id": ORIGINAL, "author": INNER, "text": "Independent source"}
        ingest_page(self.db, {"posts": [self.wrapper, self.original]})
        self.vid = self.db.execute(
            """SELECT v.variant_id FROM media_variants v JOIN media_slots s USING(slot_id)
               JOIN post_versions p ON p.version_id=s.post_version_id WHERE p.post_id=%s""",
            (WRAPPER,),
        ).fetchone()["variant_id"]
        path = root / "image.png"
        Image.new("RGB", (3, 3)).save(path)
        publish_file(self.db, self.vid, path)

    def link(self, author):
        self.db.execute(
            """INSERT INTO site_links(owner_id,kind,target,x_uid) VALUES (%s,'handle',%s,%s)""",
            (self.viewer["id"], author["handle"], author["id"]),
        )

    def allow(self, grant):
        self.db.execute(
            "UPDATE site_users SET can_view_protected=%s WHERE id=%s",
            (grant, self.viewer["id"]),
        )

    def private(self):
        self.db.execute(
            """INSERT INTO private_fx_progress(job_id,kind,subject,author_uid)
               VALUES (871001,'timeline',%s,%s)""",
            (OUTER["handle"], OUTER["id"]),
        )
        self.db.execute(
            "INSERT INTO private_fx_items(job_id,post_id) VALUES (871001,%s)",
            (WRAPPER,),
        )

    def request(self, path):
        # Each request gets an independent SET LOCAL search_path and viewer.
        with self.db.transaction(force_rollback=True):
            return self.client.get("/api/" + path, buffered=True)

    def check_wrapper(self, allowed):
        status = 200 if allowed else 404
        media = self.request(f"media/{self.vid}")
        self.assertEqual(media.status_code, status)
        states = self.request(f"media-status?ids={self.vid}").json["media"]
        self.assertEqual(bool(states), allowed)
        self.assertEqual(self.request(f"posts/{WRAPPER}").status_code, status)
        rows = self.request("feed?kind=repost&owner=" + OUTER["id"]).json["posts"]
        self.assertEqual([r["id"] for r in rows], [WRAPPER] if allowed else [])

    def test_status_and_original_account_do_not_authorize_a_private_wrapper(self):
        self.private()
        self.db.execute(
            "INSERT INTO site_links(owner_id,kind,target) VALUES (%s,'status',%s)",
            (self.viewer["id"], WRAPPER),
        )
        self.check_wrapper(False)
        self.link(INNER)
        self.assertEqual(self.request(f"posts/{ORIGINAL}").status_code, 200)
        self.check_wrapper(False)
        self.link(OUTER)
        self.check_wrapper(True)
        self.allow(False)
        self.check_wrapper(False)
        self.assertEqual(self.request(f"posts/{ORIGINAL}").status_code, 200)

    def test_repost_of_a_wrapper_cannot_regrant_the_wrapper(self):
        self.private()
        third = {"id": "871003", "handle": "other_rp"}
        ingest_page(self.db, {"posts": [{**self.wrapper, "owner": third, "eventId": "871014"}]})
        self.link(third)
        self.check_wrapper(False)
        self.assertEqual(self.request(f"posts/{ORIGINAL}").status_code, 404)

    def test_remote_protection_requires_a_grant_even_without_a_private_job(self):
        self.link(OUTER)
        self.allow(False)
        self.check_wrapper(True)
        self.db.execute(
            "INSERT INTO remote_accounts(handle,user_id,reason) VALUES (%s,%s,'protected')",
            (OUTER["handle"], OUTER["id"]),
        )
        self.check_wrapper(False)
        self.allow(True)
        self.check_wrapper(True)
        self.assertEqual(self.request(f"posts/{ORIGINAL}").status_code, 404)
        self.assertEqual(self.request("accounts/" + INNER["id"]).status_code, 404)

    def test_ordinary_repost_preserves_original_post_access(self):
        self.link(OUTER)
        ingest_page(
            self.db,
            {
                "posts": [
                    {
                        **self.original,
                        "owner": OUTER,
                        "kind": "repost",
                        "eventId": "871015",
                    }
                ]
            },
        )
        self.db.execute(
            "INSERT INTO protected_authors(user_id,handle) VALUES (%s,%s)",
            (OUTER["id"], OUTER["handle"]),
        )
        rows = self.request("feed?kind=repost&owner=" + OUTER["id"]).json["posts"]
        self.assertCountEqual([row["id"] for row in rows], [ORIGINAL, WRAPPER])
        self.assertEqual(self.request(f"posts/{ORIGINAL}").status_code, 200)

    def test_single_post_and_admin_access_are_unchanged(self):
        self.private()
        self.db.execute(
            "INSERT INTO site_links(owner_id,kind,target) VALUES (%s,'status',%s)",
            (self.viewer["id"], ORIGINAL),
        )
        self.db.execute(
            "INSERT INTO protected_authors(user_id,handle) VALUES (%s,%s)",
            (INNER["id"], INNER["handle"]),
        )
        self.assertEqual(self.request(f"posts/{ORIGINAL}").status_code, 200)
        self.allow(False)
        self.assertEqual(self.request(f"posts/{ORIGINAL}").status_code, 404)
        self.viewer["role"] = "admin"
        self.check_wrapper(True)
        self.assertEqual(self.request(f"posts/{ORIGINAL}").status_code, 200)
