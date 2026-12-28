import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from worker import private_reposts
from worker.backup import export_bundle, remember, restore_bundle
from worker.backup_verify import verify_bundle
from worker.database import connect
from worker.ingest import ingest_page
from worker.media import publish_file

ORIGINAL = {
    "id": "91000",
    "author": {"id": "910", "handle": "writer"},
    "createdAt": "2026-01-01T00:00:00Z",
    "text": "Original post",
    "media": [{"kind": "image", "url": "https://pbs.twimg.com/media/shared.png"}],
    "_evidence": {"id": "91000", "type": "status"},
}


def repost(uid):
    return {
        **ORIGINAL,
        "kind": "repost",
        "owner": {"id": uid, "handle": "reader" + uid},
        "eventId": uid + "00",
        "eventAt": "2026-01-02T00:00:00Z",
    }


class RepostReuseTests(unittest.TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.journal = self.root / "journal"
        self.journal.mkdir()
        self.enterContext(
            patch.dict(
                "os.environ",
                {
                    "ARCHIVE_STORAGE": "local",
                    "ARCHIVE_MEDIA_ROOT": str(self.root / "media"),
                    "ARCHIVE_INTENT_DIR": str(self.root / "intent"),
                    "ARCHIVE_JOURNAL_DIR": str(self.journal),
                },
            )
        )

    def save(self, *posts, session=False):
        endpoint = "fxembed-session" if session else "fxembed-v2-status"
        ingest_page(self.db, {"posts": list(posts)}, "fxembed", endpoint=endpoint)

    def publish(self, pid, color):
        vid = self.db.execute(
            """SELECT variant_id FROM post_versions
             JOIN media_slots ON post_version_id=version_id JOIN media_variants USING(slot_id)
             WHERE post_id=%s ORDER BY version_id DESC LIMIT 1""",
            (pid,),
        ).fetchone()["variant_id"]
        path = self.root / (pid + ".png")
        Image.new("RGB", (4, 3), color).save(path)
        publish_file(self.db, vid, path)
        return self.db.execute(
            "SELECT object_sha256 FROM media_variants WHERE variant_id=%s", (vid,)
        ).fetchone()["object_sha256"]

    def restore(self):
        bundle = self.root / "bundle.zip"
        export_bundle(self.db, bundle)
        verify_bundle(bundle)
        self.db.rollback()
        restore_bundle(self.db, bundle, self.journal)
        return bundle

    def check_shared(self, owners, sha):
        versions = self.db.execute("""SELECT p.author_user_id, v.raw_post->>'text' AS body, m.object_sha256
                FROM posts p JOIN post_versions v USING(post_id)
                JOIN media_slots s ON s.post_version_id=v.version_id JOIN media_variants m USING(slot_id)
                WHERE post_id='91000'""").fetchall()
        self.assertEqual(
            versions,
            [{"author_user_id": "910", "body": ORIGINAL["text"], "object_sha256": sha}],
        )
        self.assertEqual(
            self.db.execute(
                "SELECT count(*) n FROM post_versions WHERE post_id='91000'"
            ).fetchone()["n"],
            1,
        )
        events = self.db.execute("""SELECT owner_user_id, source_event_id FROM timeline_events
            WHERE displayed_post_id='91000' AND event_kind='repost' ORDER BY owner_user_id""").fetchall()
        self.assertEqual(
            events,
            [{"owner_user_id": owner, "source_event_id": owner + "00"} for owner in owners],
        )

    def test_reposts_in_same_and_later_pages_capture_only_references(self):
        self.save(ORIGINAL, repost("911"), repost("912"))
        self.save(dict(repost("913"), text="short preview", media=[]))
        sha = self.publish("91000", "blue")
        self.check_shared(["911", "912", "913"], sha)
        bundle = self.restore()
        with zipfile.ZipFile(bundle) as archive:
            original, *reposts = map(json.loads, archive.read("posts.jsonl").splitlines())
            self.assertEqual(original["_endpoint"], "fxembed-v2-status")
            self.assertEqual(len(reposts), 3)
            for item in reposts:
                self.assertFalse(item["complete"])
                self.assertTrue({"media", "text", "_evidence"}.isdisjoint(item))
        self.check_shared(["911", "912", "913"], sha)
        self.assertEqual(
            self.db.execute(
                "SELECT count(*) n FROM source_records WHERE post_id='91000'"
            ).fetchone()["n"],
            1,
        )

    def test_format_three_without_private_links_replays_historical_media_slots(self):
        self.save(ORIGINAL)
        canonical_sha = self.publish(ORIGINAL["id"], "blue")
        old = dict(
            repost("911"),
            text="historical preview",
            media=[{"kind": "image", "url": "https://pbs.twimg.com/media/old.png"}],
        )
        ingest_page(
            self.db,
            {"posts": [old]},
            "fxembed",
            endpoint="fxembed-session",
            preserve_snapshots=True,
        )
        old_sha = self.publish(ORIGINAL["id"], "red")
        new, legacy = self.root / "new.zip", self.root / "legacy.zip"
        export_bundle(self.db, new)
        self.db.rollback()
        with zipfile.ZipFile(new) as src, zipfile.ZipFile(legacy, "w") as dst:
            manifest = json.loads(src.read("manifest.json"))
            manifest["metadata"].pop("privateLinks")
            dst.writestr("manifest.json", json.dumps(manifest))
            for filename in src.namelist():
                if filename not in {"manifest.json", "privateLinks.jsonl"}:
                    dst.writestr(filename, src.read(filename))
        verify_bundle(legacy)
        restore_bundle(self.db, legacy, self.journal)
        media = self.db.execute("""SELECT v.full_text, m.object_sha256
            FROM post_versions v JOIN media_slots ON post_version_id=v.version_id
            JOIN media_variants m USING(slot_id) WHERE post_id='91000' ORDER BY version_id""").fetchall()
        self.assertEqual(
            media,
            [
                {"full_text": ORIGINAL["text"], "object_sha256": canonical_sha},
                {"full_text": old["text"], "object_sha256": old_sha},
            ],
        )
        self.assertTrue(
            self.db.execute("""SELECT 1 FROM private_fx_reposts JOIN timeline_events USING(event_id)
                                          WHERE owner_user_id='911' AND displayed_post_id='91000'""").fetchone()
        )
        self.assertFalse(
            self.db.execute("SELECT 1 FROM private_fx_items WHERE post_id='91000'").fetchone()
        )

    def test_private_only_repost_never_creates_a_publication_event(self):
        self.save(repost("911"), session=True)
        self.db.execute("""INSERT INTO private_fx_progress(job_id,kind,subject,author_uid)
                       VALUES (42,'timeline','reader911','911')""")
        private_reposts.link(self.db, 42, "911", [repost("911")])
        bundle = self.restore()
        with zipfile.ZipFile(bundle) as archive:
            self.assertEqual(
                json.loads(archive.read("privateLinks.jsonl")),
                {
                    "owner_id": "911",
                    "source_event_id": "91100",
                    "post_id": "91000",
                    "retired": False,
                },
            )
        events = self.db.execute("""SELECT event_kind,owner_user_id,r.event_id IS NOT NULL AS restricted
            FROM timeline_events LEFT JOIN private_fx_reposts r USING(event_id)
            WHERE displayed_post_id='91000'""").fetchall()
        self.assertEqual(
            events, [{"event_kind": "repost", "owner_user_id": "911", "restricted": True}]
        )

    def test_linking_an_old_repost_reuses_verified_bytes_and_keeps_the_hidden_media_choice(self):
        event = repost("911")
        old = {
            **event,
            "id": event["eventId"],
            "author": event["owner"],
            "text": "转自 @writer\nold",
        }
        self.save(old)
        self.db.execute(
            "INSERT INTO private_fx_progress(job_id,kind,subject,author_uid) VALUES (42,'timeline','reader911','911')"
        )
        self.db.execute("INSERT INTO private_fx_items VALUES (42,'91100')")
        sha = self.publish("91100", "red")
        self.db.execute(
            """WITH account AS (
                   INSERT INTO site_users(username,password_hash) VALUES ('viewer','unused') RETURNING id
               ) INSERT INTO site_hidden_media(owner_id,variant_id)
               SELECT id,variant_id FROM account CROSS JOIN media_variants
               WHERE object_sha256=%s""",
            (sha,),
        )
        self.save(event)
        private_reposts.link(self.db, 42, "911", [dict(event, _upgrade=True)])
        verified = self.db.execute(
            """SELECT v.object_sha256, v.state, j.state AS download FROM post_versions pv
               JOIN media_slots m ON m.post_version_id=pv.version_id JOIN media_variants v USING(slot_id)
               JOIN jobs j ON j.media_variant_id=v.variant_id
               WHERE pv.post_id='91000' AND j.job_type='download'"""
        ).fetchone()
        self.assertEqual(
            verified, {"state": "verified", "object_sha256": sha, "download": "succeeded"}
        )
        self.assertEqual(
            self.db.execute(
                """SELECT count(*) n FROM site_hidden_media h JOIN media_variants v USING(variant_id)
                   WHERE v.object_sha256=%s""",
                (sha,),
            ).fetchone()["n"],
            2,
        )

    def test_upgraded_private_wrapper_retains_its_owner_and_only_displays_the_original(
        self,
    ):
        first, second = repost("911"), repost("912")
        wrapper = dict(
            first,
            id=first["eventId"],
            author=first["owner"],
            text="legacy copy",
            media=[{"kind": "image", "url": "https://pbs.twimg.com/media/legacy.png"}],
        )
        self.save(ORIGINAL)
        self.save(wrapper, session=True)
        old_sha = self.publish(wrapper["id"], "red")
        sha = self.publish(ORIGINAL["id"], "blue")
        self.save(dict(first, complete=False, text=None, media=[]), second, session=True)
        self.db.execute("""INSERT INTO private_fx_progress(job_id,kind,subject,author_uid)
                      VALUES (42,'timeline','reader911','911'),(43,'timeline','reader912','912')""")
        self.db.execute("INSERT INTO private_fx_items(job_id,post_id) VALUES (42,'91100')")
        private_reposts.link(self.db, 42, "911", [dict(first, _upgrade=True)])
        private_reposts.link(self.db, 43, "912", [second])
        self.check_shared(["911", "912"], sha)
        bundle = self.restore()
        self.check_shared(["911", "912"], sha)
        old = self.db.execute("""SELECT is_stub, selected_version_id, m.object_sha256
                FROM posts JOIN post_versions USING(post_id)
                JOIN media_slots ON post_version_id=version_id JOIN media_variants m USING(slot_id)
                WHERE post_id='91100'""").fetchone()
        self.assertEqual(
            old,
            {"is_stub": True, "selected_version_id": None, "object_sha256": old_sha},
        )
        links = self.db.execute("""SELECT p.author_uid, e.owner_user_id
            FROM private_fx_reposts JOIN private_fx_progress p USING(job_id)
            JOIN timeline_events e USING(event_id) WHERE displayed_post_id='91000'
            ORDER BY e.owner_user_id""").fetchall()
        self.assertEqual(
            links, [{"author_uid": uid, "owner_user_id": uid} for uid in ("911", "912")]
        )
        self.assertFalse(
            self.db.execute("SELECT 1 FROM private_fx_items WHERE post_id='91000'").fetchone()
        )
        self.assertFalse(self.db.execute("SELECT 1 FROM private_fx_runs").fetchone())
        self.assertFalse(
            self.db.execute("SELECT 1 FROM private_fx_progress WHERE job_id>=0").fetchone()
        )
        # A newer deletion applies even when the old wrapper and its media
        # are still present in this bundle.
        self.db.rollback()
        remember(ORIGINAL["id"])
        restore_bundle(self.db, bundle, self.journal)
        self.assertFalse(
            self.db.execute(
                """SELECT 1 FROM posts WHERE post_id IN ('91000','91100')
               AND (NOT is_stub OR selected_version_id IS NOT NULL)"""
            ).fetchone()
        )
        self.assertFalse(
            self.db.execute(
                "SELECT 1 FROM private_fx_reposts JOIN timeline_events USING(event_id) WHERE displayed_post_id='91000'"
            ).fetchone()
        )
