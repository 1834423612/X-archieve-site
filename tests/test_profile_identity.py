from unittest import TestCase
from unittest.mock import patch

from worker import jobs, sources
from worker.database import connect
from worker.ingest import queue
from worker.media import UpstreamError

SUSPENDED = {"code": 404, "reason": "suspended", "id": "12345"}
PUBLIC = {
    "code": 200,
    "user": {"id": "12345", "screen_name": "Example", "protected": False, "statuses": 53},
}


class ProfileIdentity(TestCase):
    def setUp(self):
        self.enterContext(
            patch.dict("os.environ", {"FXEMBED_SECONDARY_ORIGIN": "https://mirror.example"})
        )
        self.wire = self.enterContext(patch.object(sources, "request_json"))

    def test_disputed_handle_checks_numeric_owner_before_marking_suspended(self):
        self.wire.side_effect = [UpstreamError(404), SUSPENDED, PUBLIC]
        self.assertEqual(sources.public_profile("example")["statuses"], 53)
        self.assertEqual(self.wire.call_args.args[0], sources.OFFICIAL + "/2/profile/id:12345")

    def test_bad_or_unverified_second_source_does_not_confirm_a_ban(self):
        for reply, error in [
            (UpstreamError(404), "profile_unconfirmed"),
            ({"user": {**PUBLIC["user"], "id": "777"}}, "profile_mismatch"),
            ({"user": {**PUBLIC["user"], "screen_name": "another"}}, "profile_mismatch"),
            ({"user": {**PUBLIC["user"], "protected": True}}, "profile_protected"),
            (SUSPENDED, "profile_suspended"),
        ]:
            self.wire.side_effect = [SUSPENDED, reply]
            with self.subTest(error=error), self.assertRaises(sources.SourceError) as caught:
                sources.public_profile("example")
            self.assertEqual(caught.exception.code, error)
        self.wire.side_effect = [SUSPENDED, UpstreamError(429, 60)]
        with self.assertRaises(UpstreamError) as caught:
            sources.public_profile("example")
        self.assertEqual(caught.exception.status, 429)

    def test_missing_uid_is_not_evidence_and_no_request_crosses_mirror_lane(self):
        self.wire.side_effect = [{"code": 404, "reason": "suspended"}, SUSPENDED]
        for mirror in [False, True]:
            with self.assertRaises(sources.SourceError) as caught:
                sources.public_profile("example", secondary_only=mirror)
            self.assertEqual(caught.exception.code, "profile_unconfirmed")
        self.assertEqual(self.wire.call_count, 2)

    def test_existing_observation_is_only_a_hint_and_bound_profile_clears_stale_flag(self):
        db = connect()
        self.addCleanup(db.close)
        self.addCleanup(db.rollback)
        db.execute("insert into targets(handle,source,state) values('example','fxembed','syncing')")
        db.execute(
            "insert into remote_accounts(handle,user_id,reason) values('example','12345','suspended')"
        )
        queue(db, "timeline", "manual", {"handle": "example", "source": "fxembed"})
        self.wire.side_effect = [UpstreamError(404), PUBLIC, {"results": []}]
        jobs.process(db, jobs.claim(db, lane="source"))
        self.assertEqual(
            self.wire.call_args_list[1].args[0], sources.OFFICIAL + "/2/profile/id:12345"
        )
        self.assertEqual(
            db.execute("select user_id from targets where handle='example'").fetchone()["user_id"],
            "12345",
        )
        self.assertIsNotNone(
            db.execute("select resolved_at from remote_accounts where handle='example'").fetchone()[
                "resolved_at"
            ]
        )
