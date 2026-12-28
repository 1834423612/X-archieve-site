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
        self.enterContext(
            patch.object(api, "connect", return_value=nullcontext(self.db))
        )
        self.viewer = self.db.execute(
            """INSERT INTO site_users(username,password_hash,can_view_protected)
               VALUES ('reader_rp','fixture',true) RETURNING id,role"""
        ).fetchone()
        self.enterContext(
            patch.object(site_auth, "current_user", return_value=self.viewer)
        )
        self.client = api.app.test_client()
        self.wrapper = {
            "id": WRAPPER,
            "eventId": WRAPPER,
            "kind": "repost",
            "owner": OUTER,
            "author": OUTER,
            "text": "Reposted snapshot",
            "media": [
                {"kind": "image", "url": "https://pbs.twimg.com/media/fixture.png"}
            ],
        }
        self.original = {
            "id": ORIGINAL,
            "author": INNER,
            "text": "Independent source",
            "media": [
                {"kind": "image", "url": "https://pbs.twimg.com/media/original.png"}
            ],
        }
        ingest_page(self.db, {"posts": [self.wrapper, self.original]})
        self.vid = self.publish_image(root, WRAPPER, "red")
        self.original_vid = self.publish_image(root, ORIGINAL, "blue")

    def publish_image(self, root, pid, color):
        vid = self.db.execute(
            """SELECT v.variant_id FROM media_variants v JOIN media_slots s USING(slot_id)
               JOIN post_versions p ON p.version_id=s.post_version_id WHERE p.post_id=%s""",
            (pid,),
        ).fetchone()["variant_id"]
        path = root / f"{pid}.png"
        Image.new("RGB", (3, 3), color=color).save(path)
        publish_file(self.db, vid, path)
        return vid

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

    def add_event(self, owner, event_id, *, private=True):
        event = {**self.original, "kind": "repost", "owner": owner, "eventId": event_id}
        ingest_page(self.db, {"posts": [event]})
        if not private:
            return
        self.db.execute(
            """INSERT INTO private_fx_progress(job_id,kind,subject,author_uid,include_reposts)
               VALUES (%s,'timeline',%s,%s,true)""",
            (int(event_id), owner["handle"], owner["id"]),
        )
        self.assertEqual(
            self.db.execute(
                """INSERT INTO private_fx_reposts(job_id,event_id)
                   SELECT %s,event_id FROM timeline_events WHERE owner_user_id=%s
                   AND source_event_id=%s AND displayed_post_id=%s AND event_kind='repost'""",
                (int(event_id), owner["id"], event_id, ORIGINAL),
            ).rowcount,
            1,
        )

    def link_status(self, pid):
        self.db.execute(
            "INSERT INTO site_links(owner_id,kind,target) VALUES (%s,'status',%s)",
            (self.viewer["id"], pid),
        )

    def reposts(self, owner):
        rows = self.request("feed?kind=repost&owner=" + owner["id"]).json["posts"]
        return [post for post in rows if post["id"] == ORIGINAL]

    def test_detail_only_restores_the_visible_repost_that_was_opened(self):
        other = {"id": "871003", "handle": "other_rp"}
        self.add_event(OUTER, "871051")
        self.add_event(other, "871052")
        self.link(INNER)
        self.link(OUTER)
        self.link(other)
        path = f"posts/{ORIGINAL}"
        self.assertEqual(self.request(path).json["post"]["kind"], "original")
        for account in (OUTER, other):
            event = self.reposts(account)[0]["eventId"]
            post = self.request(path + "?eventId=" + event).json["post"]
            self.assertEqual(post["owner"]["id"], account["id"])
            self.assertEqual(post["author"]["id"], INNER["id"])
            self.assertEqual(post["eventId"], event)
            self.assertEqual(
                self.request(f"posts/{WRAPPER}?eventId={event}").status_code, 404
            )
        self.allow(False)
        self.assertEqual(self.request(path).status_code, 200)
        self.assertEqual(self.request(path + "?eventId=" + event).status_code, 404)
        self.assertEqual(self.request(path + "?eventId=-1").status_code, 400)

    def check_original(self, allowed):
        self.assertEqual(
            self.request(f"posts/{ORIGINAL}").status_code, 200 if allowed else 404
        )
        media = self.request(f"media/{self.original_vid}")
        self.assertEqual(media.status_code, 200 if allowed else 404)
        states = self.request(f"media-status?ids={self.original_vid}").json["media"]
        self.assertEqual(bool(states), allowed)

    def test_private_event_needs_owner_link_and_grant_even_if_owner_is_public_now(self):
        self.add_event(OUTER, "871020")
        self.check_original(False)
        self.link(OUTER)
        self.allow(False)
        self.check_original(False)
        self.assertEqual(self.reposts(OUTER), [])
        self.allow(True)
        self.check_original(True)
        (post,) = self.reposts(OUTER)
        self.assertEqual(post["owner"]["id"], OUTER["id"])
        self.assertEqual(post["author"]["id"], INNER["id"])
        self.assertEqual(post["text"], self.original["text"])
        self.assertEqual(post["media"][0]["id"], str(self.original_vid))
        self.allow(False)
        self.check_original(False)

    def test_independent_author_keeps_public_access_when_the_private_event_is_removed(
        self,
    ):
        self.add_event(OUTER, "871020")
        self.link(INNER)
        self.allow(False)
        self.check_original(True)
        self.assertEqual(self.reposts(OUTER), [])
        self.assertFalse(
            self.db.execute(
                "SELECT public_post_locked(%s,%s) AS locked", (ORIGINAL, INNER["id"])
            ).fetchone()["locked"]
        )
        self.db.execute("DELETE FROM timeline_events WHERE source_event_id='871020'")
        self.assertIsNone(
            self.db.execute(
                "SELECT FROM private_fx_reposts WHERE job_id=871020"
            ).fetchone()
        )
        self.check_original(True)

    def test_public_original_link_grants_post_and_media_without_repost_identity(self):
        self.add_event(OUTER, "871020")
        self.link_status("871020")
        self.check_original(False)
        self.link_status(ORIGINAL)
        self.check_original(True)
        self.assertEqual(self.reposts(OUTER), [])
        self.assertEqual(self.request("accounts/" + OUTER["id"]).status_code, 404)
        self.link(OUTER)
        self.allow(False)
        self.check_original(True)
        self.assertEqual(self.reposts(OUTER), [])
        self.assertEqual(
            self.request(f"posts/{ORIGINAL}").json["post"]["owner"]["id"], INNER["id"]
        )

    def test_status_link_cannot_open_media_from_a_private_repost_alone(self):
        self.add_event(OUTER, "871020")
        # Simulate an original first seen only inside the authorized timeline.
        self.db.execute(
            """DELETE FROM timeline_events WHERE displayed_post_id=%s AND event_kind='original'""",
            (ORIGINAL,),
        )
        self.link_status(ORIGINAL)
        self.check_original(False)
        self.assertEqual(self.request("accounts/" + INNER["id"]).status_code, 404)
        ingest_page(self.db, {"posts": [self.original]})
        self.check_original(True)
        self.assertEqual(self.reposts(OUTER), [])

    def test_multiple_owners_share_one_post_and_media_but_never_share_grants(self):
        other = {"id": "871003", "handle": "other_rp"}
        public = {"id": "871004", "handle": "public_rp"}
        self.add_event(OUTER, "871020")
        self.add_event(other, "871021")
        self.add_event(public, "871022", private=False)
        self.link(other)
        self.check_original(True)
        self.assertEqual(len(self.reposts(other)), 1)
        self.assertEqual(self.reposts(OUTER), [])
        self.assertEqual(self.reposts(public), [])
        self.allow(False)
        self.check_original(False)
        self.link(public)
        self.check_original(True)
        self.assertEqual(len(self.reposts(public)), 1)
        self.assertEqual(self.reposts(other), [])
        self.viewer["role"] = "admin"
        for owner in (OUTER, other, public):
            (row,) = self.reposts(owner)
            self.assertEqual(row["media"][0]["id"], str(self.original_vid))
        self.assertEqual(
            self.db.execute(
                """SELECT count(*) AS n FROM post_versions WHERE post_id=%s""",
                (ORIGINAL,),
            ).fetchone()["n"],
            1,
        )

    def test_status_and_original_account_do_not_authorize_a_private_wrapper(self):
        self.private()
        self.link_status(WRAPPER)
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
        ingest_page(
            self.db, {"posts": [{**self.wrapper, "owner": third, "eventId": "871014"}]}
        )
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
        self.link_status(ORIGINAL)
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
