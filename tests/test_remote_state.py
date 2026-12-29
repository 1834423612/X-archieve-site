from unittest import TestCase
from unittest.mock import patch

import test_api

from worker import reader
from worker.media import UpstreamError
from worker.sources import Conversation, SourceError, public_profile, public_status


class RemoteStateTests(TestCase):
    def setUp(self):
        test_api.ApiTests.setUp(self)
        self.db.execute(
            "INSERT INTO targets(handle,source,user_id) VALUES ('testfolio','fxembed','999')"
        )
        self.single = {
            "job_id": 17,
            "job_type": "status",
            "payload": {"id": "912", "source": "fxembed"},
        }
        self.account = {
            "job_id": 22,
            "job_type": "timeline",
            "payload": {"handle": "testfolio", "source": "fxembed", "userId": "999"},
        }

    def test_explicit_suspension_and_deleted_tombstone_are_not_transient_errors(self):
        with patch(
            "worker.sources.request_json",
            return_value={"code": 404, "reason": "suspended", "id": "999","screen_name":"testfolio"},
        ):
            with self.assertRaises(SourceError) as suspended:
                public_profile("testfolio")
            self.assertEqual(suspended.exception.code, "profile_suspended")
        with patch(
            "worker.sources.request_json",
            return_value={
                "status": {"type": "tombstone", "id": "912", "reason": "deleted"}
            },
        ):
            with self.assertRaises(SourceError) as gone:
                public_status("912", None, Conversation())
            self.assertEqual(gone.exception.code, "post_deleted")

    def test_unavailable_never_removes_or_excludes_a_backup(self):
        from worker.remote_state import record_failure, record_success

        for status in [429, 500, 503]:
            record_failure(self.db, self.single, UpstreamError(status))
            record_failure(self.db, self.account, UpstreamError(status))
        self.assertEqual(reader.feed(self.db, {"remote": "unavailable"})["total"], 0)
        self.assertIsNone(reader.accounts(self.db, "999")["remoteState"])
        record_failure(self.db, self.single, UpstreamError(404))
        self.assertEqual(
            reader.detail(self.db, "912")["post"]["remoteState"], "unavailable"
        )
        record_failure(self.db, self.single, SourceError("Gone", "post_deleted"))
        record_failure(self.db, self.account, SourceError("Suspended", "profile_suspended"))
        self.assertIsNone(reader.accounts(self.db, "999")["remoteState"])
        with patch(
            "worker.sources.request_json",
            return_value={
                "code": 404,
                "reason": "suspended",
                "id": "999",
                "screen_name": "testfolio",
            },
        ):
            with self.assertRaises(SourceError) as confirmed:
                public_profile("testfolio")
        record_failure(self.db, self.account, confirmed.exception)
        self.assertEqual(reader.accounts(self.db, "999")["remoteState"], "suspended")
        self.assertEqual(reader.accounts(self.db)[0]["remoteState"], "suspended")
        result = reader.feed(self.db, {"remote": "unavailable"})
        self.assertEqual(result["posts"][0]["remoteState"], "deleted")
        self.assertEqual(result["posts"][0]["text"], self.post["text"])
        self.assertFalse(
            self.db.execute("SELECT FROM exclusions WHERE post_id='912'").fetchone()
        )
        record_success(self.db, self.account, [], None)
        self.assertEqual(reader.accounts(self.db, "999")["remoteState"], "suspended")
        record_success(self.db, self.account, [self.post], None)
        self.assertEqual(reader.feed(self.db, {"remote": "unavailable"})["total"], 1)
        record_success(self.db, self.single, [self.post], None)
        self.assertEqual(reader.feed(self.db, {"remote": "unavailable"})["total"], 0)
        self.assertIsNone(reader.accounts(self.db, "999")["remoteState"])

    def test_reply_cursor_error_does_not_mark_main_post_deleted(self):
        from worker.remote_state import record_failure

        self.db.execute(
            "INSERT INTO source_progress(scope,state,endpoint) VALUES('17:fxembed','in_progress','fxembed-v2-conversation')"
        )
        record_failure(self.db, self.single, UpstreamError(404))
        self.assertIsNone(reader.detail(self.db, "912")["post"]["remoteState"])

    def test_ambiguous_errors_cannot_assert_suspension_or_deletion(self):
        from worker.sources import check_visibility

        check_visibility("/2/profile/testfolio", {"code": 500, "reason": "suspended"})
        check_visibility("/2/status/912", {"code": 429, "reason": "deleted"})
        check_visibility("/2/status/912", {"id": "777", "reason": "deleted"})
        check_visibility(
            "/2/status/912", {"status": {"id": "912", "reason": "deleted"}}
        )

    def test_quote_tombstone_can_only_label_existing_archives(self):
        from worker.remote_state import record_success
        from worker.sources import convert

        def observe(reason, pid="912"):
            row = {
                "id": "1200",
                "text": "notice",
                "author": {"id": "123"},
                "quote": {"type": "tombstone", "id": pid, "reason": reason},
            }
            record_success(self.db, self.single, convert(row, False), None)

        observe("suspended", "911")
        self.assertIsNone(reader.accounts(self.db, "999")["remoteState"])
        observe("private")
        self.assertEqual(
            reader.detail(self.db, "912")["post"]["remoteState"], "restricted"
        )
        observe("suspended")
        self.assertIsNone(reader.accounts(self.db, "999")["remoteState"])
        self.assertEqual(reader.accounts(self.db, "999")["unavailablePosts"], 1)
        self.assertEqual(
            reader.detail(self.db, "912")["post"]["text"], self.post["text"]
        )

    def test_status_disappearance_counts_for_repost_owner(self):
        from worker.ingest import ingest_page
        from worker.remote_state import record_failure

        ingest_page(
            self.db,
            {
                "posts": [
                    {
                        **self.post,
                        "kind": "repost",
                        "eventId": "1248",
                        "owner": {"id": "812", "handle": "repeater"},
                    }
                ]
            },
        )
        record_failure(self.db, self.single, UpstreamError(404))
        result = reader.feed(self.db, {"owner": "812", "remote": "unavailable"})
        self.assertEqual(result["total"], 1)
        self.assertEqual(reader.accounts(self.db, "812")["unavailablePosts"], 1)
