"""Only synthetic public HTTP and an isolated PostgreSQL transaction."""

import json
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

from psycopg.types.json import Jsonb

from worker import jobs, provider_limit, queue_metrics, sources
from worker.database import connect
from worker.ingest import queue
from worker.media import UpstreamError


def response(status=200, data=None, headers=None):
    reply = Mock(status=status, headers=headers or {})
    reply.read.return_value = json.dumps(data or {}).encode()
    return nullcontext(reply)


class QueueMetrics(TestCase):
    def test_transport_report_models_shared_and_independent_lanes_without_open_minutes(self):
        self.db.execute("""
            INSERT INTO queue_source_minutes(minute,source,requests,failed,limited,saved_pages,added,
                                            last_at,last_route,last_ok)
            SELECT date_trunc('minute',now())-age*interval '1 minute',source,calls,0,0,0,0,now(),'statuses',true
            FROM (VALUES ('pool',0,1000),('pool',1,1),('pool',2,7),('pool',3,8),('pool',4,16),
                  ('pool',5,17),('pool',6,127),('pool',7,128),('pool',1440,129),('pool',1441,5000),
                  ('official',1,200)) AS sample(source,age,calls)
        """)
        report = (Path(__file__).resolve().parents[1] / "scripts/source-usage.sql").read_text()
        rows = {r["source"]: r for r in self.db.execute(report)}
        pool = rows["pool"]
        self.assertEqual((pool["active_minutes"], pool["reads"], pool["peak_per_minute"]), (8, 433, 129))
        self.assertEqual(pool["estimated_upgrades"], 31)
        self.assertEqual(pool["estimated_upgrades_8_lanes"], 57)
        self.assertAlmostEqual(float(pool["estimated_savings_8_lanes_pct"]), 86.84, places=2)
        self.assertIsNone(rows["official"]["estimated_upgrades_8_lanes"])
        self.assertIsNone(rows["official"]["estimated_savings_8_lanes_pct"])

    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.enterContext(
            patch.dict(
                "os.environ",
                {
                    "FXEMBED_SECONDARY_ORIGIN": "https://mirror.example.org",
                    "FXEMBED_POOL_ORIGIN": "",
                },
            )
        )
        self.enterContext(
            patch("worker.queue_metrics.connect", return_value=nullcontext(self.db))
        )
        self.enterContext(
            patch("worker.queue_metrics._pending", queue_metrics.buffer())
        )
        self.enterContext(
            patch("worker.provider_limit.official_gate")
        ).enter.return_value = 0
        self.enterContext(patch("worker.sources.pace"))
        self.enterContext(patch("worker.sources._pause_until", {}))
        pool = self.enterContext(patch("worker.sources.urllib3.PoolManager"))
        self.transport = pool.return_value.__enter__.return_value.request
        self.db.execute(
            "INSERT INTO targets(handle,user_id,source,state) VALUES ('fixture','9','fxembed','syncing')"
        )
        queue(
            self.db,
            "timeline",
            "fixture",
            {
                "handle": "fixture",
                "userId": "9",
                "scope": "fixture",
                "source": "fxembed",
            },
        )
        self.job = jobs.claim(self.db, lane="source")
        self.rows = [{"id": str(self.job["job_id"])}]

    def read(self):
        queue_metrics.flush(force=True)
        return queue_metrics.dashboard(self.db, self.rows)

    def test_minute_trend_breaks_down_reads_by_source_without_doubling_totals(self):
        self.db.execute("""
            INSERT INTO queue_source_minutes
                (minute,source,requests,failed,limited,saved_pages,added,last_at,last_route,last_status,last_ok)
            SELECT date_trunc('minute',now()) - age * interval '1 minute',
                source,requests,failed,0,0,0,now(),'media',200,true
            FROM (VALUES (2,'official',4,1),(2,'pool',2,0),(2,'mirror',1,1),
                         (1,'official',5,2)) AS readings(age,source,requests,failed)
        """)
        data = self.read()
        older, newer = [minute for minute in data["trend"] if minute["requests"]]
        self.assertEqual(older["sources"], {
            "official": {"requests": 4, "succeeded": 3, "failed": 1},
            "pool": {"requests": 2, "succeeded": 2, "failed": 0},
            "mirror": {"requests": 1, "succeeded": 0, "failed": 1},
        })
        self.assertEqual(newer["sources"], {
            "official": {"requests": 5, "succeeded": 3, "failed": 2},
        })
        self.assertEqual((data["requests"], data["succeeded"], data["failed"]), (12, 8, 4))
        for minute in data["trend"]:
            if not minute["requests"]:
                self.assertEqual(minute["sources"], {})
            for field in ("requests", "succeeded", "failed"):
                self.assertEqual(minute[field], sum(s[field] for s in minute["sources"].values()))

    def test_busy_pool_is_a_subset_of_failed_requests_not_a_quota_or_success(self):
        origin = sources.pool_client.ORIGIN
        self.transport.side_effect = [
            response(503, headers={"X-Fx-Pool-Wait-Ms": "3450"}),
            response(503),
            response(503, headers={"X-Fx-Pool-Wait-Ms": "invalid"}),
            response(200, data={"code": 200}),
            response(429, headers={"X-Fx-Pool-Wait-Ms": "5000", "Retry-After": "60"}),
        ]
        for error in (provider_limit.Waiting, UpstreamError, UpstreamError, None, UpstreamError):
            with (
                self.assertRaises(error) if error else nullcontext(),
                queue_metrics.track(self.job),
                sources._public_origin(origin),
            ):
                sources.request_json(origin + "/2/conversation/10", {}, {})
            queue_metrics.flush(force=True)
        data = self.read()
        for stats in (data, self.rows[0]["requestStats"]):
            for counts in (stats, stats["sources"]["pool"]):
                self.assertEqual(
                    tuple(counts[k] for k in ("requests", "succeeded", "failed", "limited", "poolWaits")),
                    (5, 1, 4, 1, 1),
                )
        self.assertEqual(sum(t["poolWaits"] for t in data["trend"]), 1)

    def test_pool_article_pages_count_empty_and_new_separately(self):
        with queue_metrics.track(self.job):
            for added in (0, 2):
                attempt = Mock(provider="fxembed_pool", status=200)
                queue_metrics.dispatched(attempt, "https://example.org/2/profile/id:9/articles", {})
                queue_metrics.finished(attempt, True)
                queue_metrics.saved_listing(added)
        pool = self.read()["sources"]["pool"]
        self.assertEqual(
            (pool["requests"], pool["savedPages"], pool["measuredPages"],
             pool["emptyPages"], pool["added"]),
            (2, 2, 2, 1, 2),
        )

    def test_new_public_jobs_are_attributed_once_even_after_a_retry_or_detach(self):
        self.db.execute(
            "UPDATE jobs SET created_at=now()-interval '1 day',attempts=3,updated_at=now()"
        )
        self.db.execute(
            """INSERT INTO targets(handle,user_id,source,state,next_sync)
               VALUES ('firstscan',NULL,'fxembed','ready',now()),
                      ('scheduled','17','fxembed','waiting',now())"""
        )
        jobs.schedule(self.db)
        # A main timeline can become history after a page limit, without a new job.
        self.db.execute(
            """UPDATE jobs SET payload=payload||'{"backlog":true}'::jsonb
               WHERE payload->>'handle'='scheduled'"""
        )
        for kind, payload in (
            (
                "timeline",
                {"handle": "firstscan", "backlog": True, "recoveryRoute": "media"},
            ),
            ("timeline", {"handle": "anchor", "anchors": [], "anchorPostId": "41"}),
            ("status", {"id": "42", "replyQueue": True, "replyRechecks": 1}),
            ("status", {"id": "43", "replyRechecks": 1}),
            ("status", {"id": "44", "replyQueue": True, "privateUid": "71"}),
            ("status", {"id": "45", "replyQueue": True}),
        ):
            queue(
                self.db,
                kind,
                payload.get("id") or payload["handle"],
                {"source": "fxembed", **payload},
            )
        self.db.execute("INSERT INTO exclusions(post_id) VALUES ('45')")
        data = self.read()
        self.assertEqual(data["created"], 6)
        self.assertEqual(
            data["createdBy"], {"sync": 2, "history": 1, "replies": 1, "other": 2}
        )
        self.assertEqual(sum(row["created"] for row in data["trend"]), 6)

    def test_reply_queue_admission_limit_tracks_the_effective_setting(self):
        for setting, expected in (("7", 7), ("0", 0), ("invalid", 0), ("105", 100)):
            with (
                self.subTest(setting=setting),
                patch.dict("os.environ", {"ARCHIVE_REPLY_QUEUE_LIMIT": setting}),
            ):
                self.assertEqual(self.read()["replyQueueLimit"], expected)

    def test_real_attempts_follow_the_issuer_across_fallback_and_failure(self):
        self.transport.side_effect = [
            response(500, {"message": "DO-NOT-LOG"}),
            response(data={"user": {"screen_name": "fixture", "id": "9"}}),
            TimeoutError("DO-NOT-LOG"),
        ]
        with queue_metrics.track(self.job):
            sources.public_profile("fixture")
        with self.assertRaises(TimeoutError), queue_metrics.track(self.job):
            sources.fetch_page(
                "fxembed", "timeline", "id:9", "SECRET-CURSOR", profile="media"
            )
        data = self.read()
        self.assertEqual(
            (data["requests"], data["succeeded"], data["failed"]), (3, 1, 2)
        )
        self.assertEqual(data["sources"]["official"]["failed"], 2)
        self.assertEqual(data["sources"]["mirror"]["succeeded"], 1)
        self.assertEqual(data["sources"]["pool"]["requests"], 0)
        self.assertEqual((data["created"], data["completed"]), (1, 0))
        self.assertEqual(len(data["trend"]), 15)
        self.assertEqual(sum(i["requests"] for i in data["trend"]), 3)
        stats = self.rows[0]["requestStats"]
        self.assertEqual(stats["lastSource"], "official")
        self.assertEqual(stats["lastRoute"], "media")
        self.assertEqual(stats["requests"], 3)
        self.assertFalse(stats["lastOk"])
        self.assertIsNone(stats["lastStatus"])
        self.assertIsNotNone(stats["lastAt"])
        for value in ("DO-NOT-LOG", "SECRET-CURSOR", "fixture", "mirror.example.org"):
            self.assertNotIn(value, json.dumps([data, self.rows]))

    def test_body_errors_are_counted_but_configuration_preflight_and_cooldowns_are_not(
        self,
    ):
        self.transport.side_effect = [
            response(data={"code": 500}),
            response(data={"code": 429, "retryAfter": 99}),
        ]
        for _ in range(3):
            with self.assertRaises(UpstreamError), queue_metrics.track(self.job):
                sources.public_profile("fixture", official_only=True)
        with (
            self.assertRaises(sources.SourceError),
            queue_metrics.track(self.job),
            sources.pool_primary(),
        ):
            sources.public_profile("fixture")
        with (
            patch(
                "worker.sources.pace",
                side_effect=provider_limit.Waiting(datetime.now(UTC)),
            ),
            self.assertRaises(provider_limit.Waiting),
            queue_metrics.track(self.job),
        ):
            sources.public_profile("fixture")
        data = self.read()
        self.assertEqual(self.transport.call_count, 2)
        self.assertEqual((data["requests"], data["failed"], data["limited"]), (2, 2, 1))
        self.assertEqual(self.rows[0]["requestStats"]["lastStatus"], 429)

    def test_private_paid_and_untracked_requests_are_absent(self):
        self.transport.side_effect = [response(data={"results": []}) for _ in range(5)]
        for kind, payload in (
            ("download", {"source": "fxembed"}),
            ("timeline", {"source": "fxembed", "privateUid": "9"}),
            ("timeline", {"source": "twitterapi"}),
            ("status", {"source": "fxembed", "requiresLogin": True}),
        ):
            with queue_metrics.track(
                {**self.job, "job_type": kind, "payload": payload}
            ):
                sources.fetch_page("fxembed", "timeline", "id:9", None)
        sources.fetch_page("fxembed", "timeline", "id:9", None)
        data = self.read()
        self.assertEqual(data["requests"], 0)
        self.assertIsNone(self.rows[0]["requestStats"]["lastAt"])

    def test_numeric_profile_confirmation_and_invalid_http_success_are_tracked(self):
        self.transport.side_effect = [
            response(404),
            response(data={"user": {"id": "9", "screen_name": "fixture"}}),
            response(data={"unexpected": True}),
        ]
        with queue_metrics.track(self.job):
            sources.public_profile("fixture", prior_uid="9")
        with self.assertRaises(sources.SourceError), queue_metrics.track(self.job):
            sources.public_profile("fixture", official_only=True)
        data = self.read()
        self.assertEqual((data["requests"], data["failed"]), (3, 2))
        self.assertEqual((data["lastStatus"], data["lastOk"]), (200, False))
        self.assertEqual(data["lastRoute"], "profile")

    def test_access_changes_hide_even_previous_job_activity(self):
        self.transport.return_value = response(data={"results": []})
        with queue_metrics.track(self.job):
            sources.fetch_page("fxembed", "timeline", "id:9", None)
        self.read()
        self.assertEqual(self.rows[0]["requestStats"]["requests"], 1)
        self.db.execute(
            "INSERT INTO remote_accounts(handle,user_id,reason) VALUES ('fixture', '9', 'protected')"
        )
        data = self.read()
        self.assertEqual(data["created"], 0)
        self.assertEqual(
            data["createdBy"], {"sync": 0, "history": 0, "replies": 0, "other": 0}
        )
        self.assertEqual(self.rows[0]["requestStats"]["requests"], 0)
        # The anonymous traffic total stays stable, with no link back to a target.
        self.assertEqual(data["requests"], 1)
        self.assertNotIn("fixture", json.dumps(data))

    def test_optional_pool_mismatch_preserves_primary_failure_and_does_not_count_as_success(
        self,
    ):
        self.enterContext(
            patch(
                "worker.pool_client._headers", return_value={"Authorization": "fixture"}
            )
        )
        self.transport.side_effect = [
            response(500),
            response(502),
            response(data={"user": {"id": "121", "screen_name": "wrong"}}),
        ]
        with self.assertRaises(UpstreamError) as raised, queue_metrics.track(self.job):
            sources.public_profile("fixture")
        self.assertEqual(raised.exception.status, 502)
        data = self.read()
        self.assertEqual((data["requests"], data["failed"]), (3, 3))
        self.assertEqual(
            (data["lastSource"], data["lastStatus"], data["lastOk"]),
            ("pool", 200, False),
        )

    def test_valid_conversation_is_a_successful_request_not_a_completed_job(self):
        self.transport.return_value = response(
            data={
                "status": {
                    "id": "100",
                    "text": "first",
                    "author": {"id": "9", "screen_name": "fixture"},
                },
                "replies": [],
            },
        )
        with queue_metrics.track({**self.job, "job_type": "status"}):
            sources.public_status("100", None, sources.Conversation())
        data = self.read()
        self.assertEqual(
            (data["requests"], data["succeeded"], data["completed"]), (1, 1, 0)
        )
        self.assertEqual((data["lastRoute"], data["lastStatus"]), ("conversation", 200))

    def test_late_worker_flush_does_not_overwrite_a_more_recent_result(self):
        self.transport.side_effect = [response(500), response(data={"results": []})]
        with patch("worker.queue_metrics._next_flush", float("inf")):
            with self.assertRaises(UpstreamError), queue_metrics.track(self.job):
                sources.public_profile("fixture", official_only=True)
            delayed = queue_metrics._pending.pop()
            with queue_metrics.track(self.job):
                sources.fetch_page("fxembed", "timeline", "id:9", None)
        self.read()
        queue_metrics._pending.append(delayed)
        data = self.read()
        for total in (data, self.rows[0]["requestStats"]):
            self.assertEqual((total["requests"], total["failed"]), (2, 1))
            self.assertEqual(
                (total["lastRoute"], total["lastStatus"], total["lastOk"]),
                ("replies", 200, True),
            )

    def test_real_pool_pages_count_new_top_level_records_once(self):
        self.enterContext(
            patch(
                "worker.pool_client._headers",
                return_value={"Authorization": "SECRET-HEADER"},
            )
        )
        self.enterContext(patch("worker.pool_client.enabled", return_value=True))
        post = {
            "id": "100",
            "text": "first",
            "author": {"id": "9", "screen_name": "fixture"},
        }
        self.transport.side_effect = [
            response(data={"results": [post], "poolPage": "p1." + "z" * 48}),
            response(data={"results": [post, {**post, "id": "101"}]}),
        ]
        with queue_metrics.track(self.job), sources.pool_primary():
            jobs.process_mirror(self.db, self.job, pool=True)
        next_job = jobs.claim(self.db, lane="pool")
        self.assertIsNotNone(next_job)
        with queue_metrics.track(next_job), sources.pool_primary():
            jobs.process_mirror(self.db, next_job, pool=True)
        data = self.read()
        pool = data["sources"]["pool"]
        self.assertEqual(
            (pool["requests"], pool["savedPages"], pool["added"]), (2, 2, 2)
        )
        self.assertEqual(
            (
                pool["measuredPages"],
                pool["duplicates"],
                pool["excluded"],
                pool["emptyPages"],
            ),
            (2, 1, 0, 0),
        )
        self.assertEqual(data["completed"], 0)
        self.assertEqual(self.rows[0]["requestStats"]["sources"]["pool"]["added"], 2)
        for value in ("SECRET-HEADER", "p1." + "z" * 48):
            self.assertNotIn(value, json.dumps([data, self.rows]))

    def test_pool_counts_unique_top_level_ids_even_if_quoted_first(self):
        self.enterContext(
            patch(
                "worker.pool_client._headers", return_value={"Authorization": "fixture"}
            )
        )
        self.enterContext(patch("worker.pool_client.enabled", return_value=True))
        self.db.execute("INSERT INTO exclusions(post_id) VALUES ('103')")
        base = {
            "id": "100",
            "text": "first",
            "author": {"id": "9", "screen_name": "fixture"},
        }
        quoted = {**base, "id": "101"}
        context = {**base, "id": "102"}
        ignored = {**base, "id": "103"}
        self.transport.side_effect = [
            response(
                data={
                    "results": [
                        {**base, "quote": quoted},
                        quoted,
                        quoted,
                        {**base, "id": "104", "quote": context},
                        ignored,
                    ],
                    "poolPage": "p1." + "y" * 48,
                }
            ),
            response(
                data={"results": [base, base, ignored], "poolPage": "p1." + "z" * 48}
            ),
            response(data={"results": []}),
        ]
        for i in range(3):
            job = self.job if not i else jobs.claim(self.db, lane="pool")
            with queue_metrics.track(job), sources.pool_primary():
                jobs.process_mirror(self.db, job, pool=True)
            self.read()  # exercise additive flushes to the same counters
        stats = self.read()
        for pool in (
            stats["sources"]["pool"],
            self.rows[0]["requestStats"]["sources"]["pool"],
        ):
            self.assertEqual(
                (pool["savedPages"], pool["measuredPages"], pool["emptyPages"]),
                (3, 3, 1),
            )
            self.assertEqual(
                (pool["added"], pool["duplicates"], pool["excluded"]), (3, 1, 2)
            )
        # The context-only quote was still saved, but not counted as a listing result.
        saved = self.db.execute(
            "SELECT post_id FROM posts WHERE NOT is_stub ORDER BY post_id"
        ).fetchall()
        self.assertEqual([r["post_id"] for r in saved], ["100", "101", "102", "104"])
        self.assertEqual(
            self.db.execute(
                "SELECT payload->'pool'->'added' AS n FROM jobs WHERE job_id=%s",
                (self.job["job_id"],),
            ).fetchone()["n"],
            3,
        )

    def test_pre_migration_totals_do_not_pretend_old_pages_were_measured(self):
        self.db.execute("""INSERT INTO queue_source_minutes VALUES
           (date_trunc('minute',now()),'pool',6,0,0,6,3,now(),'replies',200,true)""")
        self.enterContext(
            patch(
                "worker.pool_client._headers", return_value={"Authorization": "fixture"}
            )
        )
        self.transport.return_value = response(data={"results": []})
        with queue_metrics.track(self.job), sources.pool_primary():
            jobs.process_mirror(self.db, self.job, pool=True)
        pool = self.read()["sources"]["pool"]
        self.assertEqual((pool["savedPages"], pool["added"]), (7, 3))
        self.assertEqual(
            (
                pool["measuredPages"],
                pool["emptyPages"],
                pool["duplicates"],
                pool["excluded"],
            ),
            (1, 1, 0, 0),
        )

    def test_rolled_back_pool_writes_and_expired_windows_never_inflate_saved_counts(
        self,
    ):
        self.enterContext(
            patch(
                "worker.pool_client._headers", return_value={"Authorization": "fixture"}
            )
        )
        self.transport.side_effect = [response(data={"results": []})]
        with (
            self.assertRaises(RuntimeError),
            queue_metrics.track(self.job),
            sources.pool_primary(),
        ):
            sources.fetch_page(
                "fxembed", "timeline", "id:9", None, profile="media", secondary=True
            )
            queue_metrics.saved_listing(12)
            raise RuntimeError("rolled back")
        data = self.read()
        pool = data["sources"]["pool"]
        self.assertEqual(
            (pool["requests"], pool["savedPages"], pool["added"]), (1, 0, 0)
        )
        self.assertEqual(
            (
                pool["measuredPages"],
                pool["emptyPages"],
                pool["duplicates"],
                pool["excluded"],
            ),
            (0, 0, 0, 0),
        )
        self.db.execute(
            "UPDATE queue_source_minutes SET minute=minute-interval '16 minutes'"
        )
        self.assertEqual(self.read()["requests"], 0)
        self.assertEqual(self.rows[0]["requestStats"]["requests"], 1)

    def test_only_final_public_jobs_contribute_to_completion_trend(self):
        self.db.execute(
            "UPDATE jobs SET state='succeeded',lease_owner=NULL,lease_until=NULL"
        )
        for kind, payload in (
            ("download", {"source": "fxembed"}),
            ("timeline", {"source": "fxembed", "privateUid": "9"}),
            ("status", {"source": "fxembed", "scope": "partial", "id": "21"}),
            (
                "status",
                {"source": "fxembed", "scope": "private", "id": "22", "userId": "88"},
            ),
            ("status", {"source": "fxembed", "scope": "old", "id": "23"}),
        ):
            self.db.execute(
                """INSERT INTO jobs(job_type,dedupe_key,payload,state) VALUES (%s,%s,%s,'succeeded')""",
                (kind, payload.get("scope", kind), Jsonb(payload)),
            )
        self.db.execute(
            "INSERT INTO protected_authors(user_id,handle) VALUES ('88','private')"
        )
        self.db.execute("""INSERT INTO source_progress(scope,state,reply_state,reported_replies)
            VALUES ('partial:fxembed','complete','status_only',2)""")
        self.db.execute(
            "UPDATE jobs SET created_at=now()-interval '1 day',updated_at=now()-interval '1 day' WHERE dedupe_key='old'"
        )
        data = self.read()
        self.assertEqual((data["created"], data["completed"]), (2, 1))
        self.assertEqual(sum(row["completed"] for row in data["trend"]), 1)
        self.assertEqual(sum(row["created"] for row in data["trend"]), 2)
