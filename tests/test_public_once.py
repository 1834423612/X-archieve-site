"""Manual head reads must not resume the automated crawler. No live services."""

from contextlib import nullcontext
from unittest import TestCase
from unittest.mock import patch

from worker import ingest, provider_limit, public_once, route_health, sources
from worker.database import connect

REQUEST = sources.request_json
AUTHOR = {
    "id": "910",
    "screen_name": "Writer",
    "name": "Writer",
    "protected": False,
    "joined": "Tue Mar 21 20:50:14 +0000 2006",
    "location": "Columbus",
    "about_account": {"based_in": "US", "username_changes": {"count": 3}},
}
OTHER = {"id": "911", "screen_name": "reader"}
POST = {"author": AUTHOR, "id": "701", "text": "Hello"}
ROWS = [
    POST,
    {**POST, "id": "702", "replying_to_status": "900"},
    {**POST, "id": "703", "article": {"content": {"blocks": [{"text": "Article body"}]}}},
    {**POST, "id": "704", "author": OTHER, "reposted_by": AUTHOR},
    {
        **POST,
        "id": "705",
        "replying_to_status": "900",
        "media": {"photos": [{"url": "https://pbs.twimg.com/media/example.jpg"}]},
    },
    {**POST, "id": "706", "author": OTHER},
]


class PublicOnceTests(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.db.execute("""INSERT INTO targets(handle,user_id,source,state,capture_policy)
            VALUES ('writer','910','fxembed','paused',
                    '{"original": false, "reply": false, "repost": false, "comments": true}')""")
        self.db.execute(
            "INSERT INTO source_progress(scope,state,cursor,pages) VALUES ('writer:fxembed','ready','keep',8)"
        )
        for module in (public_once, route_health, provider_limit):
            self.enterContext(patch.object(module, "connect", return_value=nullcontext(self.db)))
        self.http = self.enterContext(patch.object(sources, "request_json"))

    def row(self, query):
        return self.db.execute(query).fetchone()

    def test_each_listing_filters_on_owner_and_kind_without_advancing_a_checkpoint(self):
        for section, route, ids in (
            ("statuses", "statuses", ["701"]),
            ("replies", "statuses", ["702", "705"]),
            ("articles", "articles", ["703"]),
            ("media", "media", ["705"]),
            ("reposts", "statuses", ["704"]),
        ):
            with self.subTest(section=section), self.db.transaction(force_rollback=True):
                target = self.row("SELECT * FROM targets WHERE handle='writer'")
                progress = self.row("SELECT * FROM source_progress WHERE scope='writer:fxembed'")
                self.http.reset_mock()
                self.http.return_value = {"results": ROWS, "cursor": {"bottom": "next"}}
                result = public_once.execute("Writer", section)
                params = {"count": 20, "cursor": None}
                if section == "replies":
                    params["with_replies"] = "true"
                self.http.assert_called_once_with(sources.OFFICIAL + "/2/profile/id:910/" + route, params, {})
                self.assertEqual(result["authorId"], "910")
                self.assertEqual(result["saved"], len(ids))
                events = self.db.execute(
                    "SELECT * FROM timeline_events ORDER BY displayed_post_id"
                ).fetchall()
                self.assertEqual([e["displayed_post_id"] for e in events], ids)
                self.assertEqual({e["owner_user_id"] for e in events}, {"910"})
                if section == "reposts":
                    self.assertEqual(
                        self.row("SELECT author_user_id FROM posts WHERE post_id='704'")["author_user_id"],
                        "911",
                    )
                self.assertEqual(public_once.execute("Writer", section)["saved"], 0)
                self.assertEqual(target, self.row("SELECT * FROM targets WHERE handle='writer'"))
                self.assertEqual(
                    progress, self.row("SELECT * FROM source_progress WHERE scope='writer:fxembed'")
                )
                self.assertIsNone(self.row("SELECT 1 FROM jobs WHERE job_type<>'download'"))

    def test_article_preview_is_not_silently_accepted_as_an_empty_list(self):
        self.http.return_value = {"results": [{**POST, "article": {"title": "Preview"}}]}
        with self.assertRaises(sources.SourceError) as error:
            public_once.execute("writer", "articles")
        self.assertEqual(error.exception.code, "article_preview")
        self.assertIsNone(self.row("SELECT 1 FROM posts"))
        self.http.assert_called_once()

    def test_profile_without_active_target_and_explicit_author(self):
        self.db.execute("DELETE FROM targets WHERE handle='writer'")
        ingest.ingest_page(self.db, {"posts": sources.convert(POST, False)})
        self.http.return_value = {"profile": AUTHOR}
        result = public_once.execute("writer", "profile", expected_uid="910")
        self.http.assert_called_once_with(sources.OFFICIAL + "/2/profile/id:910", {"about_account": "1"}, {})
        self.assertEqual(result["saved"], 1)
        data = self.row("SELECT fx_profile,source_created_at FROM users WHERE user_id='910'")
        self.assertEqual(data["source_created_at"].year, 2006)
        self.assertEqual(data["fx_profile"]["location"], "Columbus")
        self.assertEqual(data["fx_profile"]["about_account"]["username_changes"]["count"], 3)
        self.assertIsNone(self.row("SELECT 1 FROM targets WHERE handle='writer'"))
        self.assertIsNone(self.row("SELECT 1 FROM jobs"))

    def test_unresolved_handle_must_use_verified_numeric_id_and_stop_after_empty_head(self):
        self.db.execute("UPDATE targets SET user_id=NULL")
        self.http.side_effect = [{"profile": AUTHOR}, {"results": [], "cursor": {"bottom": "opaque"}}]
        result = public_once.execute("Writer", "articles")
        self.assertEqual(result["saved"], 0)
        self.assertEqual(result["authorId"], "910")
        self.assertEqual(
            [c.args[0] for c in self.http.call_args_list],
            [
                sources.OFFICIAL + "/2/profile/writer",
                sources.OFFICIAL + "/2/profile/id:910/articles",
            ],
        )
        self.assertEqual(
            self.row("SELECT user_id,state FROM targets WHERE handle='writer'"),
            {"user_id": "910", "state": "paused"},
        )
        self.assertIsNone(self.row("SELECT 1 FROM jobs"))

    def test_disabled_target_can_refresh_without_reactivating_sync(self):
        self.db.execute("UPDATE targets SET state='disabled'")
        before = self.row("SELECT * FROM targets WHERE handle='writer'")
        self.http.return_value = {"profile": AUTHOR}
        self.assertEqual(public_once.execute("writer", "profile")["saved"], 1)
        self.assertEqual(self.row("SELECT * FROM targets WHERE handle='writer'"), before)
        self.assertIsNone(self.row("SELECT 1 FROM jobs"))

    def test_excluded_and_previously_protected_repost_sources_are_not_saved(self):
        self.db.execute("INSERT INTO exclusions(post_id) VALUES ('701')")
        self.db.execute("INSERT INTO protected_authors(user_id,handle) VALUES ('911','reader')")
        self.http.return_value = {"results": ROWS}
        for section in ("statuses", "reposts"):
            self.assertEqual(public_once.execute("writer", section)["saved"], 0)
        self.assertIsNone(self.row("SELECT 1 FROM posts"))
        self.assertIsNone(self.row("SELECT 1 FROM jobs"))

    def test_existing_login_required_task_blocks_public_read_without_protected_row(self):
        ingest.queue(self.db, "timeline", "private:test", {"source": "fxembed", "handle": "writer"})
        self.db.execute("""UPDATE jobs SET state='paused',last_error_code='profile_login_required'
                           WHERE dedupe_key='private:test'""")
        with self.assertRaises(sources.SourceError) as caught:
            public_once.execute("writer", "replies")
        self.assertEqual(caught.exception.code, "profile_login_required")
        self.http.assert_not_called()

    def test_numeric_guest_cannot_open_a_protected_unresolved_account_listing(self):
        self.db.execute("UPDATE targets SET user_id=NULL")
        self.db.execute("INSERT INTO protected_authors(user_id,handle) VALUES ('910','previous')")
        self.http.return_value = {"profile": AUTHOR}
        with self.assertRaises(sources.SourceError) as caught:
            public_once.execute("writer", "replies")
        self.assertEqual(caught.exception.code, "profile_protected")
        self.http.assert_called_once()
        self.assertIsNone(self.row("SELECT user_id FROM targets WHERE handle='writer'")["user_id"])

    def test_two_slots_and_normalized_handle_do_not_queue_duplicate_work(self):
        self.db.execute("""INSERT INTO targets(handle,user_id,source)
                           VALUES ('second','920','fxembed'),('third','930','fxembed')""")

        def read(url, *args):
            if "id:910" in url:
                self.assertEqual(public_once.execute("second", "articles")["saved"], 0)
                with self.assertRaises(sources.SourceError) as caught:
                    public_once.execute("WRITEr", "media")
                self.assertEqual(caught.exception.code, "manual_busy")
            elif "id:920" in url:
                with self.assertRaises(sources.SourceError) as caught:
                    public_once.execute("third", "media")
                self.assertEqual(caught.exception.code, "manual_busy")
            return {"results": []}

        self.http.side_effect = read
        public_once.execute("writer", "statuses")
        self.assertEqual(self.http.call_count, 2)
        self.assertEqual(public_once.execute("third", "media")["saved"], 0)

    def test_throttled_read_propagates_and_prevents_immediate_retry(self):
        self.http.side_effect = REQUEST
        with (
            patch.object(sources, "pace"),
            patch.object(provider_limit.official_gate, "enter", return_value=0),
            patch.object(provider_limit.official_gate, "finish"),
            patch.object(sources, "_request_json", side_effect=sources.UpstreamError(429, 120)) as raw,
        ):
            with self.assertRaises(sources.UpstreamError) as caught:
                public_once.execute("writer", "profile")
            self.assertEqual(caught.exception.retry_after, 120)
            with self.assertRaises(provider_limit.Waiting):
                public_once.execute("writer", "statuses")
            raw.assert_called_once()
        self.assertIsNone(self.row("SELECT 1 FROM jobs"))

    def test_reject_untrusted_or_private_identity_before_and_after_request(self):
        with self.assertRaises(ValueError):
            public_once.execute("writer", "comments")
        with self.assertRaises(sources.SourceError):
            public_once.execute("writer", "profile", expected_uid="911")
        self.db.execute("INSERT INTO protected_authors(user_id,handle) VALUES ('910','former')")
        with self.assertRaises(sources.SourceError) as caught:
            public_once.execute("writer", "statuses")
        self.assertEqual(caught.exception.code, "profile_protected")
        self.http.assert_not_called()
        self.db.execute("DELETE FROM protected_authors")

        def became_private(*args):
            self.db.execute("INSERT INTO protected_authors(user_id,handle) VALUES ('910','writer')")
            return {"results": [POST]}

        self.http.side_effect = became_private
        with self.assertRaises(sources.SourceError):
            public_once.execute("writer", "statuses")
        self.assertIsNone(self.row("SELECT 1 FROM posts"))

    def test_authorization_checked_again_before_writing_and_never_retried(self):
        checks = []

        def authorize(db):
            checks.append(db)
            if len(checks) > 1:
                raise PermissionError("revoked")

        self.http.return_value = {"results": [POST]}
        with self.assertRaises(PermissionError):
            public_once.execute("writer", "statuses", authorize=authorize)
        self.http.assert_called_once()
        self.assertEqual(checks, [self.db, self.db])
        self.assertIsNone(self.row("SELECT 1 FROM posts"))

    def test_failed_and_mixed_results_do_not_leave_background_jobs_or_untrusted_data(self):
        for body in (
            {"results": [{**POST, "author": OTHER}]},
            {"results": [{**POST, "author": {**AUTHOR, "protected": True}}]},
            {"results": [{**POST, "author": {**AUTHOR, "screen_name": "another"}}]},
            {"results": [POST, {"author": OTHER}]},
            {"profile": {**AUTHOR, "id": "911"}},
        ):
            with self.subTest(body=body):
                self.http.return_value = body
                with self.assertRaises(sources.SourceError):
                    public_once.execute("writer", "profile" if "profile" in body else "statuses")
                self.assertIsNone(self.row("SELECT 1 FROM posts"))
                self.assertIsNone(self.row("SELECT 1 FROM jobs"))

    def test_cooldown_busy_and_timeout_release_without_retry(self):
        self.db.execute("""INSERT INTO timeline_health(source,route,pagination,retry_at)
                           VALUES ('official','statuses',false,now()+interval '1 hour')""")
        with self.assertRaises(route_health.Cooling):
            public_once.execute("writer", "statuses")
        self.http.assert_not_called()
        self.db.execute("DELETE FROM timeline_health")

        def blocked(*args):
            with self.assertRaises(sources.SourceError) as caught:
                public_once.execute("writer", "profile")
            self.assertEqual(caught.exception.code, "manual_busy")
            raise TimeoutError

        self.http.side_effect = blocked
        with self.assertRaises(TimeoutError):
            public_once.execute("writer", "statuses")
        self.http.assert_called_once()
        self.http.side_effect = None
        self.http.return_value = {"results": [POST]}
        self.assertEqual(public_once.execute("writer", "statuses")["saved"], 1)
        self.assertIsNone(self.row("SELECT 1 FROM jobs"))
