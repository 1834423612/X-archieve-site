from unittest import TestCase
from unittest.mock import patch

from test_reader_context import record

from worker import crawl, reader, remote_state
from worker.database import connect
from worker.ingest import exclude, ingest_page, queue
from worker.sources import SourceError


class ProtectedAuthors(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)

    def save(self, *posts):
        ingest_page(self.db, {"posts": list(posts)}, "fxembed", endpoint="fxembed-session")

    def test_manual_status_alone_enrolls_its_author_but_not_conversation_members(self):
        queue(self.db, "status", "chosen", {"source": "fxembed", "id": "101"})
        self.save(record("101", "7"), record("102", "8", kind="reply", replyTo="101"))
        remote_state.mark_protected(self.db, "7", "User7")
        rows = reader.accounts(self.db)
        self.assertEqual(
            [(a["id"], a["protected"], a["isTarget"]) for a in rows], [("7", True, False)]
        )
        self.assertTrue(reader.accounts(self.db, "7")["protected"])
        item = reader.detail(self.db, "101")
        self.assertTrue(item["post"]["author"]["protected"])
        self.assertFalse(item["replies"][0]["author"]["protected"])
        self.assertTrue(item["replies"][0]["parentAuthor"]["protected"])
        self.assertIsNone(self.db.execute("SELECT 1 FROM targets").fetchone())

    def test_only_explicit_owner_evidence_changes_visibility_and_recycled_handle_is_safe(self):
        self.db.execute("INSERT INTO targets(handle,user_id,source) VALUES('user7','7','fxembed')")
        self.save(record("101", "7"))
        job = {
            "job_id": 99,
            "job_type": "timeline",
            "payload": {"handle": "user7", "source": "fxembed", "anchorUserId": "7"},
        }
        remote_state.record_failure(self.db, job, SourceError("Log in", "profile_login_required"))
        self.assertFalse(reader.accounts(self.db, "7")["protected"])
        remote_state.record_failure(self.db, job, SourceError("Private", "profile_protected"))
        self.assertTrue(reader.accounts(self.db, "7")["protected"])
        remote_state.record_success(self.db, job, [record("103", "7")], None)
        remote_state.record_success(
            self.db, job, [], {"id": "8", "screen_name": "user7", "protected": False}
        )
        self.assertTrue(reader.accounts(self.db, "7")["protected"])
        self.save(record("104", "8", author={"id": "8", "handle": "user7"}))
        self.assertFalse(reader.accounts(self.db, "8")["protected"])
        remote_state.record_success(
            self.db, job, [], {"id": "7", "screen_name": "user7", "protected": False}
        )
        self.assertFalse(reader.accounts(self.db, "7")["protected"])

    def test_private_quotes_require_the_specific_authorized_post_and_respect_exclusions(self):
        self.save(
            record("101", "1", quoteId="201"),
            record("102", "1", quoteId="202"),
            record("201", "2", _evidence={"author": {"protected": True}}),
            record("202", "2", _evidence={"author": {"protected": True}}),
        )
        remote_state.mark_protected(self.db, "2", "user2")
        self.db.execute(
            "INSERT INTO private_fx_progress(job_id,kind,subject,author_uid) VALUES(1,'status','201','2')"
        )
        self.db.execute("INSERT INTO private_fx_items(job_id,post_id) VALUES(1,'201')")
        self.assertTrue(reader.detail(self.db, "101")["quote"]["author"]["protected"])
        self.assertIsNone(reader.detail(self.db, "102")["quote"])
        feed = reader.feed(self.db, {"owner": "1"})
        previews = {row["id"]: row["quote"] for row in feed["posts"]}
        self.assertTrue(previews["101"]["author"]["protected"])
        self.assertIsNone(previews["102"])
        exclude(self.db, "201")
        self.assertIsNone(reader.detail(self.db, "101")["quote"])

    def test_replies_do_not_add_name_queries_and_repost_owner_is_independent(self):
        self.save(
            record("101", "1", kind="repost", owner={"id": "2", "handle": "user2"}, eventId="201")
        )
        self.save(
            *(record(str(300 + i), str(i + 3), kind="reply", replyTo="101") for i in range(40))
        )
        remote_state.mark_protected(self.db, "2", "user2")
        remote_state.mark_protected(self.db, "3", "user3")
        with patch.object(self.db, "execute", wraps=self.db.execute) as queries:
            item = reader.detail(self.db, "101")
            self.assertLessEqual(queries.call_count, 6)
        self.assertFalse(item["post"]["author"]["protected"])
        self.assertTrue(item["post"]["owner"]["protected"])
        self.assertEqual(sum(r["author"]["protected"] for r in item["replies"]), 1)

    def test_unresolved_protected_target_without_uid_is_marked_only_as_an_unresolved_handle(self):
        self.db.execute("INSERT INTO targets(handle,source) VALUES ('user7','fxembed')")
        self.db.execute("INSERT INTO remote_accounts(handle,reason) VALUES ('user7','protected')")
        self.save(record("101", "7"))
        self.assertTrue(reader.accounts(self.db)[0]["protected"])
        self.assertFalse(reader.accounts(self.db, "7")["protected"])
        self.assertTrue(crawl.targets(self.db)[0]["author"]["protected"])
