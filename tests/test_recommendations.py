"""Exercise provider boundaries before author metadata or media jobs can be created."""

from unittest import TestCase
from unittest.mock import patch

from worker.database import connect
from worker.ingest import queue
from worker.jobs import claim, process
from worker.sources import SourceError, UpstreamError


def post(pid, uid, parent=None, **extra):
    return {
        "type": "status",
        "id": pid,
        "text": "who to follow is ordinary post text",
        "author": {"id": uid, "screen_name": "user" + uid},
        "replying_to": {"status": parent} if parent else None,
        **extra,
    }


def advert(pid, parent=None, **fields):
    row = post(
        pid,
        "900",
        parent,
        media={"all": [{"type": "photo", "url": "https://pbs.twimg.com/media/unwanted.jpg"}]},
        quote=post("999", "901"),
        **fields,
    )
    row["author"].update(
        avatar_url="https://pbs.twimg.com/profile_images/unwanted.jpg",
        banner_url="https://pbs.twimg.com/profile_banners/unwanted.jpg",
    )
    return row


class RecommendationTests(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.http = self.enterContext(patch("worker.sources.request_json"))
        self.enterContext(patch.dict("os.environ", {"FXEMBED_PROFILE_ORIGIN": ""}))

    def run_page(self):
        self.db.execute("UPDATE jobs SET run_after=now() WHERE state='ready'")
        process(self.db, claim(self.db, lane="source"))

    def check_saved(self, expected, users):
        self.assertEqual(
            {r["post_id"] for r in self.db.execute("SELECT post_id FROM posts")}, set(expected)
        )
        self.assertEqual(
            {r["user_id"] for r in self.db.execute("SELECT user_id FROM users")}, set(users)
        )
        self.assertFalse(
            self.db.execute(
                "SELECT 1 FROM profile_assets WHERE user_id IN ('900','901')"
            ).fetchone()
        )
        self.assertFalse(self.db.execute("SELECT 1 FROM jobs WHERE job_type='download'").fetchone())
        self.assertFalse(self.db.execute("SELECT 1 FROM parse_failures").fetchone())
        self.assertFalse(
            self.db.execute(
                "SELECT 1 FROM source_records WHERE body::text LIKE '%unwanted%'"
            ).fetchone()
        )

    def test_conversation_only_keeps_connected_replies_and_their_quotes(self):
        queue(self.db, "status", "post", {"id": "10", "source": "fxembed"})
        self.http.return_value = {
            "status": post("10", "1", replies=1, whoToFollow=[advert("20")["author"]]),
            "replies": [
                post("12", "3", "11", quote=post("13", "4")),
                advert("20"),
                advert("21", "20"),
                advert("22", "10", is_recommended=True),
                post("11", "2", "10"),
                advert("23", "24"),
                advert("24", "23"),
                advert("25", "22"),
            ],
            "thread": [advert("26", "10", type="who_to_follow"), post("27", "5", "12")],
            "cursor": {"bottom": "next"},
        }
        self.run_page()
        self.http.return_value = {"replies": [post("28", "6", "27"), advert("29", "20")]}
        self.run_page()
        self.check_saved(["10", "11", "12", "13", "27", "28"], ["1", "2", "3", "4", "5", "6"])
        row = self.db.execute("SELECT reply_ids,direct_reply_ids FROM source_progress").fetchone()
        self.assertEqual(row, {"reply_ids": ["11", "12", "27", "28"], "direct_reply_ids": ["11"]})

    def test_timeline_filters_suggestions_before_expanding_context(self):
        self.db.execute("INSERT INTO targets(handle,source,user_id) VALUES ('user1','fxembed','1')")
        queue(self.db, "timeline", "tl", {"handle": "user1", "source": "fxembed"})
        self.http.return_value = {
            "results": [
                post("10", "1", "11", quote=post("12", "3")),
                post("11", "2"),
                {**post("13", "4"), "reposted_by": {"id": "1", "screen_name": "user1"}},
                {"type": "who_to_follow", "users": [advert("20")["author"]]},
                advert("21", type="suggested_user"),
                advert("22", entry_id="who-to-follow-22"),
                advert("23", recommendation=True),
                advert("26", social_context={"type": "YouMightLike"}),
                {"type": "user", "id": "900", "name": "unwanted"},
                post("14", "1", quote=advert("24", type="recommendation")),
                post("15", "1", recommended_users=[advert("25")["author"]]),
            ]
        }
        self.run_page()
        self.check_saved(["10", "11", "12", "13", "14", "15"], ["1", "2", "3", "4"])
        self.assertEqual(
            self.db.execute("SELECT head_ids FROM targets").fetchone()["head_ids"],
            ["10", "13", "14", "15"],
        )

    def test_legacy_checkpoint_rejects_wrong_owner_before_saving_anything(self):
        self.db.execute("INSERT INTO targets(handle,source,user_id) VALUES ('user1','fxembed','1')")
        self.db.execute(
            "INSERT INTO source_progress(scope,pages,state,cursor) VALUES ('tl:fxembed',1,'in_progress','next')"
        )
        queue(self.db, "timeline", "tl", {"handle": "user1", "source": "fxembed", "scope": "tl"})
        self.http.return_value = {"results": [advert("23")]}
        with self.assertRaisesRegex(SourceError, "owner"):
            self.run_page()
        self.check_saved([], [])

    def test_fallback_does_not_establish_identity_from_suggested_account(self):
        self.db.execute("INSERT INTO targets(handle,source) VALUES ('user900','fxembed')")
        queue(self.db, "timeline", "tl", {"handle": "user900", "source": "fxembed"})
        self.http.side_effect = [
            UpstreamError(404),
            {"results": [advert("21", type="suggested_user")]},
        ]
        with self.assertRaisesRegex(SourceError, "owner"):
            self.run_page()
        self.assertIsNone(self.db.execute("SELECT user_id FROM targets").fetchone()["user_id"])
        self.check_saved([], [])

    def test_secondary_status_provider_only_archives_requested_record(self):
        queue(self.db, "status", "post", {"id": "10", "source": "twitterapi"})
        self.http.return_value = {
            "tweets": [advert("20"), post("10", "1", quoted_tweet=post("13", "3"))]
        }
        with patch.dict("os.environ", {"TWITTERAPI_IO_KEY": "test"}):
            self.run_page()
        self.check_saved(["10", "13"], ["1", "3"])

    def test_history_search_filters_foreign_authors_and_keeps_subject_repost(self):
        queue(
            self.db,
            "window",
            "history",
            {"handle": "user1", "source": "twitterapi", "window": [0, 2000000000]},
        )
        self.http.return_value = {
            "tweets": [
                advert("80", createdAt="2025-01-01T00:00:00Z"),
                post("81", "1", createdAt="2025-01-01T00:00:00Z", retweeted_tweet=post("82", "2")),
            ]
        }
        with patch.dict("os.environ", {"TWITTERAPI_IO_KEY": "test"}):
            self.run_page()
        self.check_saved(["82"], ["1", "2"])

    def test_explicit_author_assets_are_still_queued(self):
        queue(self.db, "status", "post", {"id": "10", "source": "fxembed"})
        root = post("10", "1")
        root["author"].update(
            avatar_url="https://pbs.twimg.com/profile_images/real.jpg",
            banner_url="https://pbs.twimg.com/profile_banners/real.jpg",
            suggestedUsers=[advert("21")["author"]],
        )
        self.http.return_value = {
            "status": root,
            "replies": [advert("22", "10", type="follow_suggestion")],
        }
        self.run_page()
        self.assertEqual(
            [row["user_id"] for row in self.db.execute("SELECT user_id FROM users")], ["1"]
        )
        self.assertEqual(
            {row["role"] for row in self.db.execute("SELECT role FROM profile_assets")},
            {"avatar", "banner"},
        )
        self.assertEqual(
            [
                row["uid"]
                for row in self.db.execute(
                    "SELECT payload->>'profile' uid FROM jobs WHERE job_type='download'"
                )
            ],
            ["1", "1"],
        )
        self.assertNotIn(
            "unwanted", str(self.db.execute("SELECT body FROM source_records").fetchall())
        )
