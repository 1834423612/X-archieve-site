"""FxEmbed profile, timeline, private session and reader contracts. No live network."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from worker import backup, crawl, ingest, jobs, membership, private_fx, reader, scoped_reads, sources
from worker.database import connect

USER = {
    "type": "profile",
    "id": "500",
    "name": "Writer",
    "screen_name": "writer",
    "description": "Example",
    "raw_description": {"text": "Example", "facets": []},
    "protected": False,
    "location": "Columbus",
    "website": {"url": "https://example.org/me", "display_url": "example.org/me"},
    "joined": "Tue Mar 21 20:50:14 +0000 2006",
    "verification": {
        "verified": True,
        "type": "individual",
        "identity_verified": False,
    },
    "professional": {"category": [{"name": "Writer"}]},
    "about_account": {
        "based_in": "United States",
        "source": "Web",
        "location_accurate": False,
        "created_country_accurate": True,
        "username_changes": {"count": 0, "last_changed_at": None},
    },
    "followers": 345,
    "following": 0,
    "likes": 128,
    "statuses": 124,
    "media_count": 10,
}


class FxProfileTest(unittest.TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.db.execute(
            "INSERT INTO targets(handle,source) VALUES ('writer','fxembed')"
        )

    def test_profile_details_and_bio_facets_are_safe_and_reused_from_archived_snapshots(self):
        facet = {
            "type": "url", "indices": [3, 17], "original": "https://t.co/a",
            "replacement": "https://example.org/story", "display": "example.org/story",
        }
        profile = {
            **USER, "url": "https://x.com/writer", "profile_embed": False,
            "birthday": {"day": 19, "month": 5},
            "description": "🦆 https://example.org/story",
            "raw_description": {
                "text": "🦆 https://t.co/a",
                "facets": [
                    {**facet, "secret": "omit"},
                    {**facet, "replacement": "javascript:alert(1)"},
                    {**facet, "indices": [10, 9]},
                ],
            },
        }
        ingest.save_public_profile(self.db, "writer", profile)
        for _ in range(2):
            current = reader.accounts(self.db, "writer")["profile"]
            self.assertEqual(current["birthday"], {"day": 19, "month": 5})
            self.assertEqual(current["url"], "https://x.com/writer")
            self.assertFalse(current["profile_embed"])
            self.assertEqual(current["raw_description"], {"text": "🦆 https://t.co/a", "facets": [facet]})
            # Simulate a pre-upgrade compact profile with the complete snapshot still available.
            self.db.execute("UPDATE users SET fx_profile=NULL WHERE user_id='500'")

    def test_raw_bio_used_when_expanded_text_missing(self):
        profile = {
            **USER, "description": None, "url": "https://x.com/wrong",
            "raw_description": {"text": "@writer", "facets": [{"type": "mention", "indices": [0, 7]}]},
        }
        ingest.save_public_profile(self.db, "writer", profile)
        current = reader.accounts(self.db, "writer")
        self.assertEqual(current["bio"], "@writer")
        self.assertNotIn("url", current["profile"])
        self.assertEqual(current["profile"]["raw_description"], profile["raw_description"])

    def test_sparse_updates_do_not_drop_changes_or_verification_and_changed_bio_drops_facets(self):
        initial = {
            **USER,
            "raw_description": {"text": "Example", "facets": [{"type": "bold", "indices": [0, 7]}]},
            "verification": {**USER["verification"], "verified_at": "2018-01-04T00:00:00Z", "verified_by": "Example"},
            "about_account": {
                **USER["about_account"],
                "username_changes": {"count": 3, "last_changed_at": "2021-06-20T00:00:00Z"},
            },
        }
        ingest.save_public_profile(self.db, "writer", initial)
        ingest.save_public_profile(self.db, "writer", {
            "id": "500", "screen_name": "writer", "description": "New",
            "verification": {"verified": True, "type": "individual"},
            "about_account": {"source": "App Store"},
        })
        for account in (reader.accounts(self.db, "writer"), reader.accounts(self.db)[0]):
            current = account["profile"]
            self.assertEqual(current["about_account"], {**initial["about_account"], "source": "App Store"})
            self.assertEqual(current["verification"], initial["verification"])
            self.assertFalse(current.get("raw_description"))

    def test_legacy_evidence_only_enriches_matching_profile_not_private_or_context(self):
        post = {"id": "101", "author": USER, "text": "test"}
        ingest.ingest_page(self.db, {"posts": sources.convert(post, False)}, "fxembed", profile_ids={"500"})
        self.db.execute("UPDATE users SET fx_profile=NULL WHERE user_id='500'")
        self.db.execute("UPDATE user_snapshots SET raw_profile='{}' WHERE user_id='500'")
        current = reader.accounts(self.db, "writer")["profile"]
        self.assertEqual(current["about_account"]["username_changes"]["count"], 0)
        self.assertEqual(current["location"], "Columbus")
        self.db.execute("UPDATE source_records SET body=jsonb_set(body,'{author,id}','\"501\"')")
        self.assertFalse(reader.accounts(self.db, "writer")["profile"])

    def test_combined_profile_fetch_persists_fields_and_restores_them(self):
        data = {"code": 200, "user": {**USER, "cookie": "omit", "extra": "omit"}}
        with patch.object(sources, "request_json", return_value=data) as fetch:
            profile = sources.public_profile("writer", official_only=True)
        self.assertEqual(fetch.call_args.args[1], {"about_account": "1"})
        ingest.save_public_profile(self.db, "writer", profile)
        row = self.db.execute(
            "SELECT * FROM user_snapshots JOIN users USING(user_id) WHERE user_id='500'"
        ).fetchone()
        self.assertEqual(
            row["source_created_at"].isoformat(), "2006-03-21T20:50:14+00:00"
        )
        self.assertEqual(row["location_text"], "Columbus")
        self.assertEqual(row["external_url"], "https://example.org/me")
        self.assertEqual(
            (row["followers_count"], row["following_count"], row["source_post_count"]),
            (345, 0, 124),
        )
        self.assertNotIn("omit", json.dumps(row["raw_profile"]))
        self.assertEqual(row["raw_profile"]["raw_description"], USER["raw_description"])
        current = reader.accounts(self.db, "writer")["profile"]
        self.assertEqual(current["profession"], "Writer")
        self.assertEqual(current["about_account"]["username_changes"]["count"], 0)
        self.assertFalse(current["about_account"]["location_accurate"])
        self.assertEqual(current, reader.accounts(self.db)[0]["profile"])
        self.assertEqual(current, crawl.targets(self.db)[0]["author"].get("profile"))
        self.assertNotIn("raw_description", current)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "archive.zip"
            self.db.execute("UPDATE targets SET capture_policy=jsonb_build_object('repost',false)")
            backup.export_bundle(self.db, path)
            self.db.rollback()
            backup.restore_bundle(self.db, path, Path(directory))
            restored = self.db.execute("SELECT capture_policy FROM targets WHERE handle='writer'").fetchone()
            self.assertEqual(restored["capture_policy"], {"repost": False})
            self.assertEqual(reader.accounts(self.db, "500")["profile"], current)

    def test_status_observations_keep_about_and_respect_explicit_changes(self):
        ingest.save_public_profile(self.db, "writer", USER)
        author = {
            "id": "500",
            "screen_name": "writer",
            "followers": 0,
            "verification": {"verified": False, "type": None},
            "website": None,
        }
        post = {"id": "101", "author": author, "text": "test"}
        with patch.object(sources, "request_json", return_value={"results": [post]}):
            items, _ = sources.fetch_page(
                "fxembed", "timeline", "id:500", None, profile="statuses"
            )
        ingest.ingest_page(self.db, {"posts": items}, "fxembed", profile_ids={"500"})
        current = reader.detail(self.db, "101")["post"]["author"]["profile"]
        self.assertEqual(current["followers"], 0)
        self.assertFalse(current["verification"]["verified"])
        self.assertIsNone(current.get("website"))
        self.assertEqual(current["about_account"]["based_in"], "United States")
        self.assertEqual(current["joined"], "2006-03-21T20:50:14+00:00")
        self.assertEqual(reader.accounts(self.db, "500")["profile"], current)

    def test_authorized_profile_cannot_leak_through_public_link(self):
        ingest.save_public_profile(self.db, "writer", USER)
        target = {
            "id": "5",
            "kind": "timeline",
            "target": "writer",
            "reason": "login_required",
        }
        private_fx._archive(
            self.db,
            target,
            {"cursor": None, "seen": []},
            {"kind": "profile"},
            {"user": {**USER, "location": "Session only", "description": "Private bio",
                      "birthday": {"month": 4, "day": 2}}},
        )
        self.assertEqual(
            reader.accounts(self.db, "500")["profile"]["location"], "Session only"
        )
        member = self.db.execute(
            "INSERT INTO site_users(username,role,password_hash) VALUES ('test_reader','user','test') RETURNING id"
        ).fetchone()
        self.db.execute(
            "INSERT INTO site_links(owner_id,kind,target,x_uid) VALUES (%s,'handle','writer','500')",
            (member["id"],),
        )
        membership.scope(self.db, member)
        self.assertEqual(
            reader.accounts(self.db, "500")["profile"]["location"], "Columbus"
        )
        current = reader.accounts(self.db, "500")
        self.assertEqual(current["bio"], "Example")
        self.assertNotIn("birthday", current["profile"])
        self.assertEqual(reader.accounts(scoped_reads.Reader(self.db), "500"), current)
        scoped = membership.accounts(scoped_reads.Reader(self.db), 1)[0]
        self.assertEqual(scoped["bio"], "Example")
        self.assertNotIn("birthday", scoped["profile"])

    def test_unsupported_fields_and_untrusted_evidence_do_not_create_badges_or_links(
        self,
    ):
        user = {
            **USER,
            "website": {"url": "javascript:alert(1)"},
            "followers": -1,
            "statuses": 10**25,
            "verification": {"verified": "false", "type": "government"},
            "about_account": {"authorization": "omit", "source": "Client"},
        }
        ingest.save_public_profile(self.db, "writer", user)
        post = {"id": "102", "author": {"id": "500"}, "_evidence": {"author": USER}}
        ingest.ingest_page(self.db, {"posts": [post]})
        current = reader.accounts(self.db, "500")["profile"]
        for field in ("website", "followers", "statuses", "verification"):
            self.assertIsNone(current.get(field))
        self.assertEqual(current["about_account"], {"source": "Client"})

    def test_regular_head_refreshes_once_and_does_not_repeat_on_continuations(self):
        self.db.execute(
            """UPDATE targets SET user_id='500',last_success=now()-interval '2 days',
               state='waiting',head_ids=ARRAY['100'] WHERE handle='writer'"""
        )
        jobs.schedule(self.db)
        with patch.object(sources, "request_json") as fetch:
            post = {
                "id": "101",
                "author": {"id": "500", "screen_name": "writer"},
                "text": "test",
            }
            fetch.side_effect = [
                {"user": USER},
                {"results": [post], "cursor": {"bottom": "page2"}},
                {"results": []},
            ]
            jobs.process(self.db, jobs.claim(self.db))
            self.db.execute("UPDATE jobs SET run_after=now() WHERE job_type='timeline'")
            jobs.process(self.db, jobs.claim(self.db))
            self.assertEqual(fetch.call_count, 3)
            self.assertEqual(
                fetch.call_args_list[0].args[0], sources.OFFICIAL + "/2/profile/id:500"
            )
            self.assertEqual(
                reader.accounts(self.db, "500")["profile"]["about_account"]["source"],
                "Web",
            )
        self.db.execute("UPDATE targets SET next_sync=now(),state='waiting'")
        jobs.schedule(self.db)
        with patch.object(
            sources, "request_json", return_value={"results": [post]}
        ) as fetch:
            jobs.process(self.db, jobs.claim(self.db))
            self.assertEqual(fetch.call_count, 1)

    def test_refresh_failure_keeps_profile_and_still_archives_public_status(self):
        ingest.save_public_profile(self.db, "writer", USER)
        self.db.execute(
            "UPDATE users SET fx_profile_checked_at=now()-interval '2 days'"
        )
        self.db.execute(
            "UPDATE targets SET state='waiting',last_success=now()-interval '2 days'"
        )
        jobs.schedule(self.db)
        post = {
            "id": "102",
            "author": {"id": "500", "screen_name": "writer"},
            "text": "test",
        }
        with patch.object(
            sources,
            "request_json",
            side_effect=[sources.UpstreamError(503), {"results": [post]}],
        ):
            jobs.process(self.db, jobs.claim(self.db))
        self.assertEqual(
            reader.detail(self.db, "102")["post"]["author"]["profile"]["location"],
            "Columbus",
        )

    def test_repost_honors_outer_identity_and_context_gets_badge_only(self):
        original = {
            "id": "102",
            "author": {**USER, "id": "501", "screen_name": "guest"},
            "text": "test",
        }
        outer = {"id": "103", "author": USER, "reposted_status": original}
        items = sources.convert(outer, False)
        ingest.ingest_page(self.db, {"posts": items}, "fxembed", profile_ids={"500"})
        post = reader.detail(self.db, "102")["post"]
        self.assertEqual(post["owner"]["profile"]["location"], "Columbus")
        self.assertEqual(
            post["author"]["profile"],
            {"verification": {"verified": True, "type": "individual"}},
        )

    def test_session_repost_retains_only_verified_owner_profile(self):
        target = {
            "id": "5",
            "kind": "timeline",
            "target": "writer",
            "reason": "protected",
        }
        row = {"id": "104", "type": "repost", "author": {**USER, "protected": True}}
        snap = {"uid": "500", "cursor": None, "seen": [], "includeReposts": True}
        private_fx._archive(
            self.db, target, snap, {"kind": "timeline"}, {"results": [row]}
        )
        current = reader.accounts(self.db, "500")
        self.assertTrue(current["protected"])
        self.assertIsNotNone(current["profile"])
        self.assertEqual(current["profile"]["location"], "Columbus")

    def test_sparse_and_malformed_registration_times_do_not_change_joined(self):
        ingest.save_public_profile(self.db, "writer", USER)
        ingest.save_public_profile(
            self.db, "writer", {**USER, "joined": "invalid date"}
        )
        self.assertEqual(
            reader.accounts(self.db, "500")["profile"]["joined"],
            "2006-03-21T20:50:14+00:00",
        )
