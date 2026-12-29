from unittest import TestCase
from unittest.mock import patch

from psycopg.types.json import Jsonb

from worker import jobs, sources
from worker.database import connect
from worker.ingest import exclude, queue
from worker.media import UpstreamError


class PublicAccessEvidence(TestCase):
    def test_only_explicit_matched_tombstones_and_profile_reasons_are_classified(self):
        for endpoint, body, expected in (
            (
                "/2/profile/folio",
                {"code": 401, "reason": "login_required"},
                "profile_login_required",
            ),
            ("/2/profile/id:9/statuses", {"code": 403, "reason": "private"}, "profile_protected"),
            ("/2/status/42", {"code": 403, "reason": "protected"}, "post_protected"),
            (
                "/2/conversation/42",
                {"status": {"type": "tombstone", "id": "42", "reason": "private"}},
                "post_protected",
            ),
            (
                "/status/42",
                {"tweet": {"type": "tombstone", "id": "42", "reason": "login_required"}},
                "post_login_required",
            ),
            ("/2/status/42", {"code": 403, "reason": "blocked"}, "post_restricted"),
        ):
            with self.subTest(body=body):
                with self.assertRaises(sources.SourceError) as caught:
                    sources.check_visibility(endpoint, body)
                self.assertEqual(caught.exception.code, expected)

    def test_no_inference_from_recommendations_or_mismatched_ids(self):
        for item in (
            {"code": 500, "reason": "login_required"},
            {"code": 403, "message": "not authorized"},
            {"reason": "private", "id": "43"},
            {
                "status": {
                    "type": "tombstone",
                    "id": "42",
                    "reason": "protected",
                    "recommended": True,
                }
            },
            {"status": {"id": "42", "author": {"protected": True}, "text": "protected"}},
            {"status": {"id": "42", "quote": {"type": "tombstone", "reason": "private"}}},
        ):
            sources.check_visibility("/2/status/42", item)

    def test_conflicting_or_unmatched_evidence_cannot_promote_a_target(self):
        for endpoint, body in (
            ("/2/profile/folio", {"profile": {"screen_name": "other", "protected": True}}),
            ("/2/profile/id:9/media", {"id": "88", "reason": "private"}),
            ("/2/profile/folio", {"profile": {"screen_name": "folio", "protected": "false"}}),
            (
                "/2/profile/folio",
                {
                    "reason": "login_required",
                    "profile": {"screen_name": "folio", "reason": "blocked"},
                },
            ),
            (
                "/2/status/42",
                {
                    "reason": "blocked",
                    "status": {"id": "42", "type": "tombstone", "reason": "private"},
                },
            ),
            (
                "/2/status/42",
                {
                    "reason": "login_required",
                    "status": {"id": "42", "type": "tombstone", "reason": "deleted"},
                },
            ),
            (
                "/2/status/42",
                {"id": "55", "status": {"id": "42", "type": "tombstone", "reason": "private"}},
            ),
        ):
            with self.subTest(body=body):
                try:
                    sources.check_visibility(endpoint, body)
                except sources.SourceError as exc:
                    self.assertNotIn(
                        exc.code,
                        {
                            "profile_protected",
                            "profile_login_required",
                            "post_login_required",
                            "post_protected",
                        },
                    )

    def test_raw_401_needs_structured_login_evidence(self):
        with (
            patch("worker.sources.pace"),
            patch("worker.sources.urllib3.PoolManager") as factory,
            patch("worker.sources._pause_until", 0),
        ):
            req = factory.return_value.__enter__.return_value.request
            response = req.return_value.__enter__.return_value
            response.status = 401
            response.headers = {}
            response.read.return_value = b'{"code":401,"reason":"login_required"}'
            with self.assertRaises(sources.SourceError) as caught:
                sources.public_status("77", None, sources.Conversation())
            self.assertEqual(caught.exception.code, "post_login_required")
            response.read.return_value = b'{"code":401}'
            with self.assertRaises(UpstreamError) as generic:
                sources.public_status("77", None, sources.Conversation())
            self.assertEqual(generic.exception.status, 401)

    def test_protected_conversation_wrapped_in_a_gateway_failure_stops_before_failover(self):
        with (
            patch("worker.sources.pace"),
            patch("worker.sources.urllib3.PoolManager") as factory,
            patch("worker.sources._pause_until", {}),
        ):
            req = factory.return_value.__enter__.return_value.request
            response = req.return_value.__enter__.return_value
            response.status = 503
            response.headers = {}
            response.read.return_value = b'{"reason":"protected"}'
            with self.assertRaises((sources.SourceError, UpstreamError)) as caught:
                sources.public_status("77", None, sources.Conversation())
            self.assertEqual(req.call_count, 1)
            self.assertEqual(caught.exception.code, "post_restricted")

    def test_pagination_error_never_identifies_the_account_as_private(self):
        with patch("worker.sources.request_json", return_value={"code": 403, "reason": "private"}):
            with self.assertRaises(UpstreamError):
                sources.fetch_page("fxembed", "timeline", "id:9", "cursor")


class PrivateTargets(TestCase):
    def setUp(self):
        from worker import private_targets

        self.targets = private_targets
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.http = self.enterContext(patch("worker.sources.request_json"))
        self.enterContext(
            patch.dict("os.environ", {"FXEMBED_SECONDARY_ORIGIN": "", "FXEMBED_PROFILE_ORIGIN": ""})
        )

    def start(self, kind, target, scope, **fields):
        if kind == "timeline":
            self.db.execute(
                "INSERT INTO targets(handle,source,state) VALUES (%s,'fxembed','syncing') ON CONFLICT DO NOTHING",
                (target.lower(),),
            )
        name = "handle" if kind == "timeline" else "id"
        queue(self.db, kind, scope, {name: target, "scope": scope, "source": "fxembed", **fields})
        return jobs.claim(self.db, lane="source")

    def fail(self, job, body):
        self.http.return_value = body
        with self.assertRaises(sources.SourceError) as caught:
            jobs.process(self.db, job)
        jobs.handle_failure(self.db, job, caught.exception)
        return str(job["job_id"])

    def test_profile_uid_survives_failed_profile_and_legacy_unknown_uid_is_allowed(self):
        job = self.start("timeline", "folio", "first")
        jid = self.fail(job, {"profile": {"screen_name": "folio", "id": "91", "protected": True}})
        row = self.targets.lookup(self.db, jid)
        self.assertEqual(set(row), {"id", "kind", "target", "uid", "reason", "observedAt", "capturePolicy"})
        self.assertEqual(row["capturePolicy"], {})
        self.assertEqual(
            (row["id"], row["kind"], row["target"], row["reason"], row["uid"]),
            (jid, "timeline", "folio", "protected", "91"),
        )
        self.assertIsInstance(row["observedAt"], str)
        self.assertEqual(
            self.db.execute("SELECT user_id FROM remote_accounts WHERE handle='folio'").fetchone()[
                "user_id"
            ],
            "91",
        )
        self.db.execute("UPDATE remote_accounts SET user_id=NULL")
        self.db.execute(
            """UPDATE jobs SET payload='{"handle":"Folio","source":"fxembed"}'::jsonb"""
        )
        self.assertIsNone(self.targets.lookup(self.db, jid)["uid"])
        self.db.execute("UPDATE targets SET state='disabled'")
        self.assertIsNone(self.targets.lookup(self.db, jid))

    def test_only_complete_consensus_for_the_same_manual_subject_is_reviewable(self):
        job = self.start("status", "81", "subject")
        jid = str(job["job_id"])
        sources = ["fxembed", "fxembed_mirror"]
        review = {"job": job["job_id"], "tried": sources, "denied": sources}
        jobs.release(self.db, job, "paused", error="sources_forbidden")

        def replace(**extra):
            self.db.execute(
                "UPDATE jobs SET payload=%s WHERE job_id=%s",
                (Jsonb({**job["payload"], "publicReview": review, **extra}), jid),
            )
            return self.targets.lookup(self.db, jid)

        self.assertIsNone(self.targets.lookup(self.db, jid))
        self.assertEqual(replace()["reason"], "sources_forbidden")
        for override in (
            {"job": 0},
            {"tried": sources + ["fxembed_pool"]},
            {"denied": ["fxembed", "fxembed"]},
            {"denied": ["fxembed"]},
            {"denied": ["fxembed", {}]},
            {"tried": ["other", "fxembed"], "denied": ["other", "fxembed"]},
        ):
            with self.subTest(override=override):
                self.assertIsNone(replace(publicReview={**review, **override}))
        for extra in (
            {"replyQueue": True},
            {"replyRechecks": 1},
            {"privateUid": "11"},
            {"cursor": "opaque"},
            {"recommended": True},
            {"mark": "bookmark"},
            {"recoveryRoute": "media"},
            {"replyHandle": "commenter"},
        ):
            with self.subTest(extra=extra):
                self.assertIsNone(replace(**extra))
        self.assertEqual(replace()["kind"], "status")
        self.db.execute("INSERT INTO posts(post_id) VALUES ('81')")
        self.db.execute("INSERT INTO remote_posts(post_id,reason) VALUES ('81','deleted')")
        self.assertIsNone(self.targets.lookup(self.db, jid))
        self.db.execute("UPDATE remote_posts SET reason='restricted' WHERE post_id='81'")
        self.assertIsNone(self.targets.lookup(self.db, jid))
        self.db.execute("DELETE FROM remote_posts WHERE post_id='81'")
        self.assertIsNotNone(self.targets.lookup(self.db, jid))
        self.db.execute(
            """INSERT INTO source_progress(scope,state,pages,cursor)
               VALUES('subject:fxembed','partial',1,'opaque')"""
        )
        self.assertIsNone(self.targets.lookup(self.db, jid))

    def test_new_login_evidence_supersedes_a_previously_resolved_incident(self):
        self.db.execute(
            """INSERT INTO remote_accounts(handle,user_id,reason,observed_at,resolved_at)
               VALUES ('folio','91','protected',now()-interval '2 days',now()-interval '1 day')"""
        )
        jid = self.fail(
            self.start("timeline", "folio", "latest"), {"reason": "login_required", "id": "91"}
        )
        self.assertEqual(self.targets.lookup(self.db, jid)["reason"], "login_required")

    def test_only_latest_explicit_manual_subject_and_its_original_id_can_be_selected(self):
        old = self.fail(self.start("status", "77", "old"), {"code": 403, "reason": "private"})
        account = self.fail(
            self.start("timeline", "folio", "profile"), {"reason": "login_required", "id": "91"}
        )
        latest = self.fail(
            self.start("status", "77", "new"),
            {
                "status": {
                    "type": "tombstone",
                    "id": "77",
                    "reason": "login_required",
                    "author": {"id": "81"},
                }
            },
        )
        rows = self.targets.list_targets(self.db)
        self.assertEqual([r["id"] for r in rows], [latest, account])
        self.assertEqual([r["uid"] for r in rows], ["81", "91"])
        self.assertEqual([r["reason"] for r in rows], ["login_required", "login_required"])
        self.assertEqual(self.targets.lookup(self.db, latest), rows[0])
        for invalid in (old, "", None, 999, "0", "91 OR 1=1", "9" * 40):
            self.assertIsNone(self.targets.lookup(self.db, invalid))
        exclude(self.db, "77")
        self.assertIsNone(self.targets.lookup(self.db, latest))
        self.db.execute("UPDATE targets SET user_id='92' WHERE handle='folio'")
        self.assertIsNone(self.targets.lookup(self.db, account))

    def test_dashboard_does_not_sort_entire_history_to_find_a_paused_subject(self):
        active = self.fail(self.start("status", "77", "old"), {"code": 403, "reason": "private"})
        self.db.execute("""INSERT INTO jobs(job_type,state,dedupe_key,payload)
              SELECT 'status','succeeded',n::text,jsonb_build_object('source','fxembed','id',n::text)
              FROM generate_series(200,700) n""")
        self.assertEqual([t["id"] for t in self.targets.list_targets(self.db)], [active])
        plan = self.db.execute(
            "EXPLAIN (ANALYZE, FORMAT JSON) " + self.targets._CANDIDATES, {"id": None}
        ).fetchone()["QUERY PLAN"][0]["Plan"]
        nodes = [plan]
        for node in nodes:
            if node["Node Type"] in ("Sort", "Incremental Sort"):
                self.assertLess(node["Actual Rows"], 500, "Historical jobs should not be ranked")
            nodes.extend(node.get("Plans", []))

    def test_appearing_only_as_comment_or_import_never_grants_manual_access(self):
        for value, fields in (
            ("mark", {"mark": "bookmark"}),
            ("enrich:12", {}),
            ("implicit", {"backlog": True}),
            ("recommended", {"recommended": True}),
        ):
            job = self.start("status", "12", value, **fields)
            jobs.handle_failure(self.db, job, sources.SourceError("Private", "post_protected"))
            self.assertEqual(self.targets.list_targets(self.db), [])

    def test_ordinary_errors_deleted_blocked_and_newer_recovery_supersede_old_evidence(self):
        for i, cause in enumerate(
            (
                UpstreamError(401),
                UpstreamError(403),
                UpstreamError(404),
                UpstreamError(500),
                sources.SourceError("Blocked", "post_restricted"),
                sources.SourceError("Deleted", "post_deleted"),
                sources.SourceError("Suspended", "post_suspended"),
            )
        ):
            jid = self.fail(
                self.start("status", str(i + 10), "first" + str(i)),
                {"code": 403, "reason": "private"},
            )
            self.assertIsNotNone(self.targets.lookup(self.db, jid))
            jobs.handle_failure(self.db, self.start("status", str(i + 10), "next" + str(i)), cause)
            self.assertIsNone(self.targets.lookup(self.db, jid))

    def test_no_target_after_success_disabled_tracking_or_later_manual_pause(self):
        jid = self.fail(
            self.start("timeline", "folio", "profile"), {"reason": "protected", "id": "91"}
        )
        self.db.execute("UPDATE remote_accounts SET resolved_at=clock_timestamp()")
        self.assertIsNone(self.targets.lookup(self.db, jid))
        self.db.execute("DELETE FROM targets")
        self.assertIsNone(self.targets.lookup(self.db, jid))
        pid = self.fail(self.start("status", "55", "post"), {"reason": "protected"})
        self.db.execute("UPDATE jobs SET last_error_code='manual_pause' WHERE job_type='status'")
        self.assertIsNone(self.targets.lookup(self.db, pid))

    def test_old_reply_page_and_an_excluded_anchor_never_authorize_private_reads(self):
        pid = self.fail(self.start("status", "77", "single"), {"reason": "protected"})
        self.db.execute("""INSERT INTO source_progress(scope,state,pages,cursor)
            VALUES('single:fxembed','partial',1,'next') ON CONFLICT(scope) DO UPDATE SET pages=1,cursor='next'""")
        self.assertIsNone(self.targets.lookup(self.db, pid))
        job = self.start("timeline", "folio", "seed", anchorPostId="55")
        jobs.handle_failure(self.db, job, sources.SourceError("Private", "profile_protected"))
        exclude(self.db, "55")
        self.assertEqual(self.targets.list_targets(self.db), [])
