from unittest import TestCase
from unittest.mock import patch

from worker import jobs, sources
from worker.database import ROOT, connect
from worker.ingest import queue
from worker.media import UpstreamError

SUSPENDED = {"code": 404, "reason": "suspended", "id": "12345"}
PUBLIC = {
    "code": 200,
    "user": {"id": "12345", "screen_name": "Example", "protected": False, "statuses": 53},
}


class ProfileIdentity(TestCase):
    def test_legacy_recheck_is_scoped_and_keeps_the_existing_checkpoint(self):
        db = connect()
        self.addCleanup(db.close)
        self.addCleanup(db.rollback)
        for name in ("example", "off", "later", "manual"):
            db.execute(
                "insert into targets(handle,source,state) values (%s,'fxembed',%s)",
                (name, "disabled" if name == "off" else "paused"),
            )
            db.execute("insert into remote_accounts(handle,reason) values(%s,'suspended')", (name,))
            queue(db, "timeline", name, {"handle": name, "source": "fxembed", "scope": name})
        db.execute("""update jobs set attempts=1, state='paused',run_after=now()+interval '1 hour',
            last_error_code=case when payload->>'handle'='manual' then 'manual_pause' else 'profile_suspended' end""")
        queue(db, "timeline", "new", {"handle": "later", "source": "fxembed"})
        db.execute(
            "insert into source_progress(scope,cursor,pages,state) values ('example:fxembed','preserved',9,'in_progress')"
        )
        db.execute((ROOT / "db/046_suspension_evidence.sql").read_text())
        self.assertEqual(
            db.execute("select handle from targets where state='syncing'").fetchall(),
            [{"handle": "example"}],
        )
        row = db.execute("""select j.state,last_error_code,attempts,cursor,run_after>=now()+interval '1 hour' as delayed
            from jobs j join source_progress p on p.scope=(j.payload->>'scope')||':fxembed'""").fetchone()
        self.assertEqual(list(row.values()), ["ready", "profile_unconfirmed", 1, "preserved", True])
        self.assertEqual(
            db.execute("select count(resolved_at) n from remote_accounts").fetchone()["n"], 4
        )

    def setUp(self):
        self.enterContext(
            patch.dict("os.environ", {"FXEMBED_SECONDARY_ORIGIN": "https://mirror.example"})
        )
        self.wire = self.enterContext(patch.object(sources, "request_json"))

    def test_disputed_handle_checks_numeric_owner_before_marking_suspended(self):
        self.wire.side_effect = [UpstreamError(404), SUSPENDED, PUBLIC]
        self.assertEqual(sources.public_profile("example")["statuses"], 53)
        self.assertEqual(self.wire.call_args.args[0], sources.OFFICIAL + "/2/profile/id:12345")

    def test_bound_profile_requires_two_explicit_matching_ids_even_without_screen_names(self):
        self.wire.side_effect = [SUSPENDED, SUSPENDED]
        with self.assertRaises(sources.SourceError) as caught:
            sources.check_bound_profile("Example", "12345")
        error = caught.exception
        self.assertEqual(
            (error.code, error.verified_handle, error.remote_uid),
            ("profile_suspended", "example", "12345"),
        )
        self.assertEqual(
            [call.args[0] for call in self.wire.call_args_list],
            [sources.OFFICIAL + "/2/profile/" + part for part in ("id:12345", "Example")],
        )

    def test_bound_profile_ambiguous_handle_never_confirms_suspension(self):
        for reply in [UpstreamError(404), {"code": 404, "reason": "suspended"}]:
            with self.subTest(reply=reply), self.assertRaises(sources.SourceError) as caught:
                self.wire.side_effect = [SUSPENDED, reply]
                sources.check_bound_profile("example", "12345")
            self.assertEqual(caught.exception.code, "profile_suspected")
            self.assertFalse(hasattr(caught.exception, "verified_handle"))

    def test_bound_profile_rejects_conflicts_and_honors_access_and_rate_limits(self):
        for replies, code in [
            ([{**SUSPENDED, "screen_name": "another"}], "profile_mismatch"),
            ([SUSPENDED, {**SUSPENDED, "id": "123"}], "profile_mismatch"),
            ([SUSPENDED, {**SUSPENDED, "screen_name": "another"}], "profile_mismatch"),
            ([SUSPENDED, {"user": {**PUBLIC["user"], "id": "123"}}], "profile_mismatch"),
            ([SUSPENDED, {"user": {**PUBLIC["user"], "protected": True}}], "profile_protected"),
            ([{"code": 404, "reason": "suspended"}], "profile_unconfirmed"),
        ]:
            with self.subTest(replies=replies), self.assertRaises(sources.SourceError) as caught:
                self.wire.side_effect = replies
                sources.check_bound_profile("example", "12345")
            self.assertEqual(caught.exception.code, code)
        for replies in (
            [UpstreamError(404)],
            [UpstreamError(403)],
            [SUSPENDED, UpstreamError(429, 60)],
            [SUSPENDED, UpstreamError(404, 90)],
        ):
            self.wire.side_effect = replies
            with self.assertRaises(UpstreamError) as caught:
                sources.check_bound_profile("example", "12345")
            self.assertIs(caught.exception, replies[-1])

    def test_bound_profile_recovery_and_healthy_path(self):
        self.wire.side_effect = [PUBLIC, SUSPENDED, PUBLIC]
        self.assertEqual(sources.check_bound_profile("example", "12345")["statuses"], 53)
        self.assertEqual(self.wire.call_count, 1)
        self.assertEqual(sources.check_bound_profile("example", "12345")["statuses"], 53)
        self.assertEqual(self.wire.call_count, 3)

    def test_bound_profile_http_errors_check_reported_identity_and_wait_before_next_request(self):
        def request(path, *_):
            if path.endswith("id:12345"):
                sources.check_visibility(path, SUSPENDED)
            sources.check_visibility(path, {**SUSPENDED, "id": "999"})

        self.wire.side_effect = request
        with self.assertRaises(sources.SourceError) as conflict:
            sources.check_bound_profile("example", "12345")
        self.assertEqual(conflict.exception.code, "profile_mismatch")
        self.assertEqual(self.wire.call_count, 2)

        def cooling(path, *_):
            sources._attempt.get().delay = 30
            sources.check_visibility(path, SUSPENDED)

        self.wire.side_effect = cooling
        with self.assertRaises(sources.SourceError) as wait:
            sources.check_bound_profile("example", "12345")
        self.assertEqual(wait.exception.retry_after, 30)
        self.assertEqual(self.wire.call_count, 3)


    def test_bad_or_unverified_second_source_does_not_confirm_a_ban(self):
        for reply, error in [
            (UpstreamError(404), "profile_unconfirmed"),
            ({"user": {**PUBLIC["user"], "id": "777"}}, "profile_mismatch"),
            ({"user": {**PUBLIC["user"], "screen_name": "another"}}, "profile_mismatch"),
            ({"user": {**PUBLIC["user"], "protected": True}}, "profile_protected"),
            (SUSPENDED, "profile_unconfirmed"),
            ({**SUSPENDED, "screen_name": "Example"}, "profile_suspended"),
            ({"code": 404, "reason": "suspended", "screen_name": "Example"}, "profile_unconfirmed"),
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
                sources.public_profile("example", secondary_only=mirror, official_only=not mirror)
            self.assertEqual(caught.exception.code, "profile_unconfirmed")
        self.assertEqual(self.wire.call_count, 2)

    def test_ambiguous_suspension_can_be_resolved_by_another_public_source(self):
        self.wire.side_effect = [{"code": 404, "reason": "suspended"}, PUBLIC]
        self.assertEqual(sources.public_profile("example")["id"], "12345")

    def test_a_numeric_echo_or_old_hint_never_confirms_suspension(self):
        self.wire.side_effect = [UpstreamError(404), {**SUSPENDED, "screen_name": "Example"}]
        with self.assertRaises(sources.SourceError) as caught:
            sources.public_profile("example", prior_uid="12345")
        self.assertEqual(caught.exception.code, "profile_unconfirmed")

    def test_http_404_cannot_skip_matching_the_actual_handle(self):
        def request(path, *_):
            sources.check_visibility(
                path,
                {**SUSPENDED, "screen_name": "example" if not path.endswith("12345") else "other"},
            )

        self.wire.side_effect = request
        with self.assertRaises(sources.SourceError) as caught:
            sources.public_profile("example")
        self.assertEqual(caught.exception.code, "profile_mismatch")

    def test_timeline_and_media_cannot_suspend_a_profile(self):
        for route in ("statuses", "media"):
            with self.subTest(route=route), self.assertRaises(sources.SourceError) as caught:
                sources.check_visibility("/2/profile/id:12345/" + route, SUSPENDED)
            self.assertEqual(caught.exception.code, "profile_unconfirmed")

    def test_suspended_listing_can_fall_back_to_a_readable_public_listing(self):
        self.wire.side_effect = [SUSPENDED, {"results": []}]
        _, _, listing = sources.anchored_page("12345", None, None)
        self.assertEqual(listing, "statuses")

    def test_existing_observation_is_only_a_hint_and_bound_profile_clears_stale_flag(self):
        db = connect()
        self.addCleanup(db.close)
        self.addCleanup(db.rollback)
        db.execute("insert into targets(handle,source,state) values('example','fxembed','syncing')")
        db.execute(
            "insert into remote_accounts(handle,user_id,reason) values('example','12345','suspended')"
        )
        queue(db, "timeline", "manual", {"handle": "example", "source": "fxembed"})
        # This profile reports 53 posts. If the replies feed is unexpectedly
        # empty, try both remaining listings without re-checking the identity.
        self.wire.side_effect = [UpstreamError(404), PUBLIC, *({"results": []} for _ in range(3))]
        jobs.process(db, jobs.claim(db, lane="source"))
        self.assertEqual(self.wire.call_count, 5)
        self.assertEqual(self.wire.call_args.args[0], sources.OFFICIAL + "/2/profile/id:12345/media")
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
