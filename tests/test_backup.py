import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from worker.backup import export_bundle, remember, restore_bundle
from worker.database import connect
from worker.ingest import ingest_page
from worker.reader import feed


class BackupTests(unittest.TestCase):
    def test_optional_source_observations_and_pins_obey_newer_exclusions(self):
        from worker.backup_verify import verify_bundle
        from worker.reader import accounts

        with tempfile.TemporaryDirectory() as dirname, connect() as db:
            root = Path(dirname)
            journal = root / "journal"
            journal.mkdir()
            dest = root / "bundle.zip"
            with patch.dict("os.environ", {"ARCHIVE_JOURNAL_DIR": str(journal)}):
                for pid in ("711", "712"):
                    ingest_page(db, {"posts": [{"id": pid, "author": {"id": "710", "handle": "notes"},
                                                  "text": "copy " + pid}]})
                    db.execute("INSERT INTO remote_posts(post_id,reason) VALUES (%s,'deleted')", (pid,))
                db.execute("INSERT INTO profile_pins(user_id,post_id) VALUES ('710','711')")
                db.execute("INSERT INTO remote_accounts(handle,user_id,reason) VALUES ('notes','710','suspended')")
                export_bundle(db, dest)
                verify_bundle(dest)
                db.rollback()
                remember("712")
                restore_bundle(db, dest, journal)
                self.assertEqual(accounts(db, "710")["remoteState"], "suspended")
                self.assertEqual(accounts(db, "710")["unavailablePosts"], 1)
                posts = feed(db, {"owner": "710", "kind": "original"})["posts"]
                self.assertEqual([p["id"] for p in posts], ["711"])
                self.assertTrue(posts[0]["pinned"])
                self.assertEqual(posts[0]["remoteState"], "deleted")
                db.rollback()

    def test_old_bundle_obeys_new_journal(self):
        with tempfile.TemporaryDirectory() as dirname, connect() as db:
            root = Path(dirname)
            with patch.dict("os.environ", {"ARCHIVE_JOURNAL_DIR": str(root / "journal")}):
                for pid in ("811", "812"):
                    ingest_page(
                        db, {"posts": [{"id": pid, "author": {"id": "800"}, "text": "backup " + pid}]}
                    )
                dest = root / "backup.zip"
                export_bundle(db, dest)
                db.rollback()
                remember("811")
                restore_bundle(db, dest, root / "journal")
                self.assertEqual([p["id"] for p in feed(db, {"q": "backup"})["posts"]], ["812"])
                db.rollback()

    def test_version_dates_and_earlier_format_two_archive(self):
        import json
        import zipfile

        with tempfile.TemporaryDirectory() as dirname, connect() as db:
            root = Path(dirname)
            journal = root / "journal"
            journal.mkdir()
            ingest_page(db, {"posts": [{"id": "841", "text": "old text", "author": {"id": "840"}}]})
            db.execute("UPDATE post_versions SET observed_at='2020-02-01T01:00:00Z' WHERE post_id='841'")
            export_bundle(db, root / "new.zip")
            db.rollback()
            restore_bundle(db, root / "new.zip", journal)
            self.assertEqual(
                db.execute(
                    "SELECT extract(year FROM observed_at) y FROM post_versions WHERE post_id='841'"
                ).fetchone()["y"],
                2020,
            )
            db.rollback()
            with zipfile.ZipFile(root / "new.zip") as src, zipfile.ZipFile(root / "old.zip", "w") as dst:
                for f in src.namelist():
                    if f in ("parseFailures.jsonl", "versionTimes.jsonl", "manifest.json"):
                        continue
                    dst.writestr(f, src.read(f))
                manifest = json.loads(src.read("manifest.json"))
                manifest["format"] = 2
                manifest["metadata"].pop("parseFailures", None)
                manifest["metadata"].pop("versionTimes", None)
                dst.writestr("manifest.json", json.dumps(manifest))
            self.assertEqual(restore_bundle(db, root / "old.zip", journal)["recordSnapshots"], 1)
            db.rollback()

    def test_profile_endpoints_round_trip_only_with_fxembed_provenance(self):
        endpoints = (
            "fxembed-profile-anchor",
            "fxembed-v2-profile-replies",
            "fxembed-v2-profile-statuses",
            "fxembed-v2-profile-media",
        )
        with tempfile.TemporaryDirectory() as dirname, connect() as db:
            root = Path(dirname)
            journal = root / "journal"
            journal.mkdir()
            path = root / "profiles.zip"
            for n, endpoint in enumerate(endpoints, 901):
                post = {
                    "id": str(n),
                    "author": {"id": "900"},
                    "text": "profile",
                    "_evidence": {"id": str(n)},
                }
                ingest_page(db, {"posts": [post]}, "fxembed", endpoint=endpoint)
            db.execute(
                """INSERT INTO source_progress(scope,state,provider,endpoint)
                   VALUES ('profile-test','media_only','fxembed',%s)""",
                (endpoints[-1],),
            )
            export_bundle(db, path)
            db.rollback()
            restore_bundle(db, path, journal)
            rows = db.execute(
                """SELECT provider,endpoint_name FROM source_records JOIN raw_responses USING(response_id)
                   WHERE post_id IN ('901','902','903','904') ORDER BY post_id"""
            ).fetchall()
            self.assertEqual(
                [(r["provider"], r["endpoint_name"]) for r in rows],
                [("fxembed", endpoint) for endpoint in endpoints],
            )
            self.assertEqual(
                db.execute("SELECT endpoint FROM source_progress WHERE scope='profile-test'").fetchone()[
                    "endpoint"
                ],
                endpoints[-1],
            )
            db.rollback()

    def test_profile_endpoint_rejects_mismatched_provider_and_unknown_route(self):
        with tempfile.TemporaryDirectory() as dirname, connect() as db:
            root = Path(dirname)
            journal = root / "journal"
            journal.mkdir()
            for source, route in (
                ("twitterapi", "fxembed-v2-profile-media"),
                ("fxembed", "fxembed-v2-profile-other"),
                ("progress", "fxembed-profile-anchor"),
            ):
                with self.subTest(source=source):
                    path = root / (source + ".zip")
                    if source == "progress":
                        db.execute(
                            """INSERT INTO source_progress(scope,state,provider,endpoint)
                               VALUES ('profile-test','media_only','twitterapi',%s)""",
                            (route,),
                        )
                    else:
                        post = {"id": "905", "author": {"id": "900"}, "text": "profile", "_evidence": {}}
                        ingest_page(db, {"posts": [post]}, source, endpoint=route)
                    export_bundle(db, path)
                    db.rollback()
                    with (
                        db.transaction(force_rollback=True),
                        self.assertRaisesRegex(ValueError, "Invalid endpoint"),
                    ):
                        restore_bundle(db, path, journal)
                    db.rollback()
