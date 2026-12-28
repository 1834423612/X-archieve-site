"""Synthetic protected responses only. No credentials or upstream calls in tests."""

import json
import os
import secrets
import tempfile
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from worker import private_fx as fx
from worker import private_runs as runs
from worker import site_auth
from worker.api import app
from worker.database import connect
from worker.ingest import exclude

ORIGIN = {"Origin": "http://localhost"}


def site_admin(db, client):
    token = secrets.token_urlsafe(32)
    admin = db.execute(
        """INSERT INTO site_users(username,role,password_hash) VALUES (%s,'admin','test')
           RETURNING id""",
        ("test_fx_" + uuid.uuid4().hex[:16],),
    ).fetchone()["id"]
    db.execute(
        """INSERT INTO site_sessions(token_hash,user_id,expires_at)
           VALUES (%s,%s,now()+interval '1 day')""",
        (site_auth._digest(token), admin),
    )
    client.set_cookie("xarchive_session", token)
    return admin


TARGET = {
    "kind": "timeline",
    "target": "example",
    "reason": "protected",
    "uid": "42",
    "observedAt": "2026-01-01T00:00:00+00:00",
}


def post(pid="11", uid="42", **kw):
    return {
        "type": "status",
        "id": pid,
        "author": {"id": uid, "screen_name": "example"},
        "text": "private canary",
        "created_timestamp": 1716500022,
        **kw,
    }


class PrivateFxTest(TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(fx, "STATE", self.dir))
        self.enterContext(
            patch.dict(os.environ, ARCHIVE_PASSWORD="", ARCHIVE_REQUIRE_LOGIN="1", ARCHIVE_API_SOCKET="")
        )
        self.tag = self.enterContext(patch.object(fx, "session_tag", return_value="b" * 64))
        self.launch = self.enterContext(patch.object(fx, "launch"))
        self.launch.return_value = {
            "code": 200,
            "results": [post()],
            "cursor": {"bottom": "opaque"},
        }
        self.jid = str(uuid.uuid4().int % 1000000000000000000)
        self.target = {**TARGET, "id": self.jid}
        self.lookup = self.enterContext(patch.object(fx, "lookup", return_value=self.target))
        self.enterContext(patch.object(fx, "list_targets", return_value=[self.target]))
        fx.initialize()
        self.client = app.test_client()
        if "simultaneous" in self._testMethodName:
            with connect() as db:
                self.admin_id = site_admin(db, self.client)
            self.addCleanup(self.cleanup)
            return
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.db.execute(
            "INSERT INTO targets(handle,source) VALUES ('example','fxembed') ON CONFLICT DO NOTHING"
        )

        @contextmanager
        def transaction():
            with self.db.transaction():
                yield self.db

        self.enterContext(patch("worker.api.connect", transaction))
        self.enterContext(patch.object(fx, "connect", transaction))
        self.enterContext(patch.object(site_auth, "connect", transaction))
        self.admin_id = site_admin(self.db, self.client)

    def cleanup(self):
        with connect() as db:
            db.execute("delete from private_fx_requests where job_id=%s", (self.jid,))
            db.execute("DELETE FROM site_users WHERE id=%s", (self.admin_id,))

    def request(self, op="query", headers=ORIGIN, **kw):
        data = {"id": self.jid}
        if op == "query":
            data.update(action="timeline", confirm=True)
        return self.client.post(
            "/api/private-fx/" + op,
            json={**data, **kw},
            headers={"X-Archive-User": str(self.admin_id), **headers},
        )

    def test_strict_site_admin_controls_even_if_general_login_is_disabled(self):
        self.assertFalse((self.dir / "access-code.txt").exists())
        request = {"id": self.jid, "action": "timeline", "confirm": True}
        path = "/api/private-fx/query"
        visitor = app.test_client()
        for enabled in ("0", "1"):
            with patch.dict(os.environ, ARCHIVE_REQUIRE_LOGIN=enabled):
                self.assertEqual(visitor.post(path, json=request, headers=ORIGIN).status_code, 401)
        self.assertEqual(self.client.post(path, json=request, headers=ORIGIN).status_code, 400)
        self.assertEqual(self.request(headers={**ORIGIN, "X-Archive-User": "0"}).status_code, 409)
        self.db.execute("UPDATE site_users SET role='user' WHERE id=%s", (self.admin_id,))
        self.assertEqual(self.request().status_code, 403)
        self.launch.assert_not_called()

    def summary(self):
        return self.client.get("/api/crawl").json["privateFx"]

    def advance(self, minutes=4):
        self.db.execute(
            """update private_fx_requests set started_at=started_at-make_interval(mins=>%s),
            finished_at=finished_at-make_interval(mins=>%s) where job_id=%s""",
            (minutes, minutes, self.jid),
        )

    def run_reposts(self, enabled):
        item = self.summary()["targets"][0]
        response = self.request(
            "run", action=item["action"], confirm=True, includeReposts=enabled
        )
        self.assertEqual(response.status_code, 202, response.json)
        self.assertIs(self.summary()["targets"][0]["includeReposts"], enabled)

    def due(self):
        self.advance()
        self.db.execute("UPDATE private_fx_runs SET due_at=now()-interval '1 minute'")

    def test_reposts_are_an_explicit_boolean_account_grant_only(self):
        for invalid in (1, "true", None, []):
            response = self.request("run", action="timeline", confirm=True, includeReposts=invalid)
            self.assertEqual(response.status_code, 400)
        self.assertEqual(self.request(includeReposts=True).status_code, 400)
        self.target.update(kind="status", target="11")
        for action in ("status", "timeline"):
            for value in (True, False):
                response = self.request("run", action=action, confirm=True, includeReposts=value)
                self.assertEqual(response.status_code, 400)
        self.assertFalse(self.db.execute("SELECT 1 FROM private_fx_runs").fetchone())
        self.launch.assert_not_called()

    def test_repost_grant_probes_zero_profile_and_only_marks_timeline_payloads(self):
        self.target["uid"] = None
        self.run_reposts(True)
        self.launch.return_value = {
            "code": 200, "user": {"id": "42", "screen_name": "example", "statuses": 0}
        }
        runs.tick()
        self.launch.assert_called_once_with({"kind": "profile", "target": "example"})
        self.assertEqual(self.summary()["targets"][0]["run"]["state"], "queued")
        self.due()
        self.launch.return_value = {"code": 404, "reason": "route_not_found"}
        runs.tick()
        self.launch.assert_called_with({"kind": "timeline", "target": "id:42", "includeReposts": True})
        self.due()
        self.launch.return_value = {"code": 200, "results": [post()]}
        with patch.object(fx, "_archive", wraps=fx._archive) as archive:
            runs.tick()
        self.launch.assert_called_with({
            "kind": "timeline", "target": "id:42", "listing": "profile_replies", "includeReposts": True,
        })
        self.assertIs(archive.call_args.args[2]["includeReposts"], True)
        self.assertIs(archive.call_args.args[3]["includeReposts"], True)
        self.assertEqual(self.summary()["targets"][0]["run"]["state"], "done")

    def test_repost_modes_preserve_independent_cursors_and_do_not_spill_into_query(self):
        self.assertEqual(self.request().status_code, 200)
        self.db.execute(
            """UPDATE private_fx_progress SET parked='{"media":{"cursor":"original-media"}}',
                      has_posts=true WHERE job_id=%s""", (self.jid,)
        )
        self.due()
        self.run_reposts(True)
        other = {**self.target, "target": "second", "id": str(int(self.jid) + 1)}
        with patch.object(fx, "list_targets", return_value=[self.target, other]):
            self.assertFalse(self.summary()["targets"][1]["includeReposts"])
        self.launch.return_value = {
            "code": 200, "results": [post("12")], "cursor": {"bottom": "repost-page"},
        }
        runs.tick()
        self.launch.assert_called_with({"kind": "timeline", "target": "id:42", "includeReposts": True})
        self.assertEqual(self.request("stop").status_code, 200)
        self.due()
        count = self.launch.call_count
        self.assertEqual(self.request(action="next").status_code, 409)
        self.assertEqual(self.launch.call_count, count)
        self.run_reposts(False)
        prior = self.db.execute("SELECT * FROM private_fx_progress WHERE job_id=%s", (self.jid,)).fetchone()
        self.assertEqual(prior["seen"], ["opaque"])
        self.assertEqual(prior["parked"]["media"]["cursor"], "original-media")
        self.assertTrue(prior["has_posts"])
        self.launch.return_value = {
            "code": 200, "results": [post("13")], "cursor": {"bottom": "original-next"},
        }
        runs.tick()
        self.launch.assert_called_with({"kind": "timeline", "target": "id:42", "cursor": "opaque"})
        self.assertEqual(self.request("stop").status_code, 200)
        self.due()
        self.run_reposts(True)
        self.launch.return_value = {"code": 200, "results": [post("14")]}
        runs.tick()
        self.launch.assert_called_with({
            "kind": "timeline", "target": "id:42", "cursor": "repost-page", "includeReposts": True,
        })
        self.assertEqual(self.summary()["targets"][0]["saved"], 4)

    def test_quota_resume_preserves_repost_mode_and_cannot_transfer_routes(self):
        self.run_reposts(True)
        with patch.object(fx, "DAILY", 1):
            runs.tick()
            self.assertEqual(self.summary()["targets"][0]["run"]["state"], "quota")
            refused = self.request("run", action="next", confirm=True, includeReposts=False)
            self.assertEqual(refused.status_code, 429)
            self.assertTrue(self.summary()["targets"][0]["includeReposts"])
        self.due()
        self.run_reposts(True)
        self.launch.return_value = {"code": 404, "reason": "route_not_found"}
        with patch.object(fx, "DAILY", 2):
            runs.tick()
        self.launch.assert_called_with({
            "kind": "timeline", "target": "id:42", "cursor": "opaque", "includeReposts": True,
        })
        self.assertEqual(self.summary()["targets"][0]["run"]["state"], "quota")
        self.due()
        self.run_reposts(False)
        self.launch.return_value = {"code": 200, "results": [post("12")]}
        runs.tick()
        self.launch.assert_called_with({"kind": "timeline", "target": "id:42"})

    def test_dashboard_is_local_only_and_rejects_arbitrary_requests(self):
        self.assertEqual(self.summary()["targets"][0]["id"], self.jid)
        self.assertEqual(self.request("read").status_code, 404)
        for req in [
            dict(accessCode="wrong"),
            dict(confirm=1),
            dict(confirm=False),
            dict(freeBinding=True),
            dict(action="next"),
            dict(target="victim"),
            dict(cursor="secret"),
            dict(headers={}),
            dict(headers={"Origin": "https://other.invalid"}),
        ]:
            self.assertGreaterEqual(self.request(**req).status_code, 400)
        self.lookup.return_value = None
        self.assertEqual(self.request().status_code, 404)
        self.launch.assert_not_called()
        self.assertEqual(self.summary()["used"], 0)

    def test_same_feed_and_media_queue_without_secret_leakage(self):
        self.launch.return_value = {
            "code": 200,
            "cursor": {"bottom": "opaque"},
            "results": [
                post(
                    media={
                        "all": [{"type": "photo", "url": "https://pbs.twimg.com/media/sensitive"}]
                    }
                ),
                post("12", "123"),
                post("13", recommended=True),
                post("14", reposted_by={"id": "123"}),
                post("15", type="thread"),
            ],
        }
        r = self.request()
        self.assertEqual(r.status_code, 200, r.json)
        self.assertEqual(r.json["saved"], 1)
        self.assertEqual(r.json["authorId"], "42")
        self.assertEqual(
            self.db.execute(
                "select post_id from private_fx_items where job_id=%s", (self.jid,)
            ).fetchall(),
            [{"post_id": "11"}],
        )
        self.assertEqual(
            self.db.execute(
                "select count(*) n from jobs where job_type='download' and payload->>'post'='11'"
            ).fetchone()["n"],
            1,
        )
        self.assertTrue(r.json["more"])
        self.assertNotIn("https://", r.text)
        self.assertNotIn("opaque", r.text)
        self.assertIn("private canary", self.client.get("/api/posts/11").text)
        self.assertNotIn("private canary", json.dumps(self.summary()))
        self.assertIn("private canary", self.client.get("/api/feed").text)
        for file in self.dir.rglob("*"):
            if file.is_file():
                self.assertNotIn(b"private canary", file.read_bytes())
        self.assertEqual(self.summary()["used"], 1)
        self.assertEqual(self.request(action="next").status_code, 429)
        self.launch.assert_called_once_with({"kind": "timeline", "target": "id:42"})
        self.advance()
        r = self.request(action="next")
        self.assertFalse(r.json["more"])
        self.launch.assert_called_with({"kind": "timeline", "target": "id:42", "cursor": "opaque"})
        self.assertEqual(self.summary()["used"], 2)

    def test_uid_lookup_is_a_separate_manual_request(self):
        self.target["uid"] = None
        self.launch.return_value = {
            "code": 200,
            "user": {"id": "42", "screen_name": "example", "protected": True},
        }
        self.assertEqual(self.summary()["targets"][0]["action"], "profile")
        self.assertTrue(self.summary()["targets"][0]["freeBinding"])
        r = self.request(action="profile")
        self.assertEqual(r.json["action"], "profile")
        self.assertEqual(self.summary()["targets"][0]["action"], "timeline")
        self.assertFalse(self.summary()["targets"][0]["freeBinding"])
        self.assertEqual(self.summary()["used"], 0)
        self.assertEqual(self.request().status_code, 429)
        self.launch.assert_called_once_with({"kind": "profile", "target": "example"})
        self.advance()
        self.launch.return_value = {"code": 200, "results": [post()]}
        self.assertEqual(self.request().status_code, 200)
        self.assertEqual(self.summary()["used"], 1)

    def test_dashboard_uses_checkpoint_even_when_request_history_was_pruned(self):
        self.assertEqual(self.request().status_code, 200)
        self.db.execute("DELETE FROM private_fx_requests WHERE job_id=%s", (self.jid,))
        self.target["uid"] = None
        item = self.summary()["targets"][0]
        self.assertEqual(item["action"], "next")
        self.assertEqual(item["authorId"], "42")
        self.assertIsNone(item["lastAt"])
        self.assertEqual(self.request(action=item["action"]).status_code, 200)
        self.launch.assert_called_with({"kind": "timeline", "target": "id:42", "cursor": "opaque"})

    def test_first_binding_is_free_even_at_quota_but_retries_count_across_jobs(self):
        self.target["uid"] = None
        self.db.execute(
            """INSERT INTO private_fx_requests(job_id,session_tag,started_at,result)
            SELECT %s,'other',clock_timestamp()-interval '16 seconds','ok'
            FROM generate_series(1,25)""",
            (self.jid,),
        )
        self.assertEqual(self.summary()["blocked"], "quota")
        self.assertIsNone(self.summary()["bindingBlocked"])
        self.launch.return_value = {"code": 500}
        self.assertEqual(self.request(action="profile", freeBinding=True).status_code, 409)
        summary = self.summary()
        self.assertEqual([summary[k] for k in ("minuteUsed", "hourlyUsed", "used")], [25, 25, 25])
        self.assertEqual(summary["bindingBlocked"], "interval")
        self.assertFalse(summary["targets"][0]["freeBinding"])
        self.target.update(id=str(int(self.jid) + 1), target="EXAMPLE")
        self.assertFalse(self.summary()["targets"][0]["freeBinding"])
        self.assertEqual(self.request(action="profile").status_code, 429)
        self.advance()
        self.assertEqual(self.request(action="profile", freeBinding=True).status_code, 409)
        self.launch.assert_called_once()
        self.assertEqual(self.request(action="profile").status_code, 409)
        self.assertEqual(self.summary()["used"], 26)
        self.assertEqual(self.launch.call_count, 2)

    def test_binding_never_bypasses_provider_pause_or_rate_limits(self):
        self.target["uid"] = None
        self.db.execute("""INSERT INTO provider_cooldowns VALUES ('fxembed',now()+interval '10 minutes')
          ON CONFLICT(provider) DO UPDATE SET retry_at=excluded.retry_at""")
        self.assertEqual(self.summary()["bindingBlocked"], "provider")
        self.assertEqual(self.request(action="profile").status_code, 429)
        self.launch.assert_not_called()
        self.db.execute("DELETE FROM provider_cooldowns WHERE provider='fxembed'")
        self.launch.return_value = {"code": 429}
        self.assertEqual(self.request(action="profile").status_code, 429)
        self.advance()
        self.target.update(target="another")
        self.assertTrue(self.summary()["targets"][0]["freeBinding"])
        self.assertEqual(self.summary()["bindingBlocked"], "rate")
        self.assertEqual(self.request(action="profile").status_code, 429)
        self.assertEqual(self.summary()["used"], 0)
        self.launch.assert_called_once()

    def test_failed_request_is_counted_without_retry_and_quota_persists(self):
        self.launch.return_value = {"code": 500, "message": "private canary"}
        budget = self.summary()
        self.assertEqual(
            [budget[k] for k in ("interval", "minuteLimit", "hourlyLimit", "limit")],
            [2.4, 25, 1200, 3000],
        )
        self.assertEqual(self.request().status_code, 409)
        self.assertEqual(self.request().status_code, 429)
        self.advance(1500)
        for window, amount in (("10 seconds", 25), ("15 minutes", 1200), ("4 hours", 3000)):
            self.db.execute(
                """insert into private_fx_requests(job_id,session_tag,result,started_at)
                select %s,'older','failed',clock_timestamp()-%s::interval from generate_series(1,%s)""",
                (self.jid, window, amount),
            )
            self.assertEqual(self.summary()["blocked"], "quota")
            self.assertEqual(self.request().status_code, 429)
            self.advance(1500)
            self.assertIsNone(self.summary()["blocked"])
        self.launch.assert_called_once()

    def test_global_limit_and_auth_failure(self):
        self.launch.return_value = {"code": 401}
        self.assertGreaterEqual(self.request().status_code, 400)
        self.advance()
        self.assertEqual(self.summary()["blocked"], "session")
        self.assertGreaterEqual(self.request().status_code, 400)
        self.tag.return_value = "c" * 64
        self.launch.return_value = {"code": 429, "retryAfter": 90000}
        self.assertEqual(self.request().status_code, 429)
        self.advance()
        self.assertEqual(self.summary()["blocked"], "rate")
        self.assertEqual(self.request().status_code, 429)
        self.assertEqual(self.launch.call_count, 2)

    def test_two_simultaneous_jobs_only_one_leaves_the_backend(self):
        ready, release = threading.Event(), threading.Event()

        def slow(_):
            ready.set()
            release.wait(10)
            return {"code": 500}

        self.launch.side_effect = slow
        other = {**self.target, "target": "other", "uid": "77", "id": str(int(self.jid) + 1)}
        self.lookup.side_effect = lambda db, jid: other if jid == other["id"] else self.target
        with ThreadPoolExecutor(1) as pool:
            first = pool.submit(self.request)
            try:
                self.assertTrue(ready.wait(4))
                with connect() as db:
                    db.execute(
                        "update private_fx_requests set started_at=started_at-interval '15 seconds' where job_id=%s",
                        (self.jid,),
                    )
                self.assertEqual(self.summary()["blocked"], "busy")
                self.assertEqual(self.request(id=other["id"]).status_code, 429)
            finally:
                release.set()
            self.assertEqual(first.result().status_code, 409)
        self.launch.assert_called_once()

    def test_lost_eligibility_during_response_does_not_archive(self):
        self.lookup.side_effect = [self.target, None]
        self.assertGreaterEqual(self.request().status_code, 400)
        self.lookup.side_effect = None
        self.assertEqual(self.summary()["targets"][0]["saved"], 0)
        self.assertEqual(self.summary()["used"], 1)

    def test_single_post_different_id_is_not_saved(self):
        self.target.update(kind="status", target="999")
        self.launch.return_value = {"code": 200, "status": post()}
        self.assertGreaterEqual(self.request(action="status").status_code, 400)
        self.assertEqual(self.summary()["targets"][0]["saved"], 0)
        self.launch.assert_called_once_with({"kind": "status", "target": "999"})

    def test_crash_cannot_erase_the_charge_or_expose_stderr(self):
        self.launch.side_effect = RuntimeError("private canary")
        r = self.request()
        self.assertGreaterEqual(r.status_code, 400)
        self.assertNotIn("private canary", r.text)
        self.assertEqual(self.summary()["used"], 1)
        self.assertEqual(self.request().status_code, 429)
        self.launch.assert_called_once()

    def test_suspended_or_disabled_author_cannot_enter_through_an_unknown_post(self):
        self.target.update(kind="status", target="11", uid=None)
        self.db.execute("update targets set state='disabled' where handle='example'")
        self.launch.return_value = {"code": 200, "status": post()}
        self.assertEqual(self.request(action="status").status_code, 409)
        self.assertEqual(self.summary()["targets"][0]["saved"], 0)

    def test_zero_remaining_even_when_ingestion_fails(self):
        self.launch.return_value["retryAfter"] = 900
        with patch.object(fx, "ingest_page", side_effect=OSError()):
            self.assertEqual(self.request().status_code, 503)
        self.advance()
        self.assertEqual(self.summary()["blocked"], "rate")
        self.assertEqual(self.request().status_code, 429)
        self.launch.assert_called_once()

    def test_global_public_pause_blocks_manual_access(self):
        self.db.execute("""insert into provider_cooldowns values ('fxembed',now()+interval '5 minutes')
          on conflict(provider) do update set retry_at=excluded.retry_at""")
        self.assertEqual(self.summary()["blocked"], "provider")
        self.assertEqual(self.request().status_code, 429)
        self.launch.assert_not_called()

    def test_single_post_and_deleted_ids_are_not_resurrected(self):
        self.target.update(kind="status", target="11", uid=None)
        self.launch.return_value = {"code": 200, "status": post()}
        r = self.request(action="status")
        self.assertEqual(r.status_code, 200, r.json)
        self.assertEqual(r.json["postId"], "11")
        self.assertEqual(self.summary()["targets"][0]["authorId"], "42")
        exclude(self.db, "11")
        self.assertEqual(self.summary()["targets"][0]["saved"], 0)
        self.advance()
        self.target.update(kind="timeline", target="example", uid="42")
        self.launch.return_value = {"code": 200, "results": [post()]}
        self.assertIn(self.request().status_code, (200, 409))
        self.assertEqual(self.client.get("/api/posts/11").status_code, 404)

    def test_target_denial_does_not_invalidate_entire_session(self):
        self.launch.return_value = {"code": 403, "reason": "protected"}
        self.assertEqual(self.request().status_code, 409)
        self.advance()
        self.assertIsNone(self.summary()["blocked"])
        self.launch.return_value = {"code": 403}
        self.assertEqual(self.request().status_code, 409)
        self.advance()
        self.assertEqual(self.summary()["blocked"], "rate")

    def test_real_job_verifies_identity_then_archives_on_the_shared_feed(self):
        from worker import private_targets

        self.jid = str(
            self.db.execute("""insert into jobs(job_type,dedupe_key,payload,state,last_error_code)
             values('timeline','example:manual','{"handle":"example","source":"fxembed"}',
             'paused','profile_protected') returning job_id""").fetchone()["job_id"]
        )
        self.db.execute(
            """insert into remote_accounts(handle,reason) values('example','protected')"""
        )
        self.lookup.side_effect = private_targets.lookup
        with patch.object(fx, "list_targets", private_targets.list_targets):
            self.assertEqual(self.summary()["targets"][0]["action"], "profile")
            self.launch.return_value = {
                "code": 200,
                "user": {
                    "id": "42",
                    "screen_name": "Example",
                    "protected": True,
                    "name": "Test",
                    "avatar_url": "https://pbs.twimg.com/profile_images/42/pic_normal.jpg",
                },
            }
            r = self.request(action="profile")
            self.assertEqual(r.status_code, 200, r.json)
            self.assertEqual(self.summary()["targets"][0]["action"], "timeline")
            author = self.summary()["targets"][0]["author"]
            self.assertEqual(
                (author["id"], author["handle"], author["name"]), ("42", "Example", "Test")
            )
            self.assertTrue(author["protected"])
            self.assertIn("avatar", author)
            self.assertNotIn("twimg.com", json.dumps(author))
            self.assertEqual(self.client.get("/api/accounts/42").json["account"]["protected"], True)
            self.advance()
            self.launch.return_value = {
                "code": 200,
                "results": [
                    post(likes=3, quote=post("12", "83")),
                    post("13", replying_to_status="11"),
                ],
                "cursor": {"bottom": "opaque"},
            }
            r = self.request()
            self.assertEqual(r.status_code, 200, r.json)
            self.assertEqual(r.json["saved"], 2)
            self.assertEqual(self.summary()["targets"][0]["action"], "next")
            self.assertEqual(self.client.get("/api/posts/12").status_code, 404)
            self.assertEqual(
                self.db.execute(
                    "select count(*) n from jobs where job_type='download' and payload->>'profile'='42'"
                ).fetchone()["n"],
                1,
            )
            self.assertEqual(
                self.db.execute("select count(*) n from users where user_id='83'").fetchone()["n"],
                0,
            )
            self.assertEqual(self.launch.call_count, 2)

    def test_conflicting_stored_owner_refuses_changed_post(self):
        self.db.execute("insert into users(user_id) values('12345')")
        self.db.execute("insert into posts(post_id,author_user_id) values('11','12345')")
        self.assertEqual(self.request().status_code, 409)
        self.assertEqual(self.summary()["targets"][0]["saved"], 0)

    def test_queued_page_cannot_return_excluded_posts(self):
        self.launch.return_value = {"code": 200, "results": [post(), post("13")]}
        exclude(self.db, "11")
        self.assertEqual(self.request().json["saved"], 1)
        self.assertEqual(self.client.get("/api/posts/11").status_code, 404)
        self.assertEqual(self.client.get("/api/posts/13").status_code, 200)

    def test_archive_shows_only_lock_for_accessible_protected_posts(self):
        self.assertEqual(self.request().status_code, 200)
        self.db.execute("INSERT INTO remote_posts(post_id,reason) VALUES ('11','restricted')")
        detail = self.client.get("/api/posts/11").json["post"]
        self.assertTrue(detail["author"]["protected"])
        self.assertIsNone(detail["remoteState"])
        account = self.client.get("/api/accounts/42").json["account"]
        self.assertEqual(account["unavailablePosts"], 0)
        self.assertNotIn("private canary", self.client.get("/api/feed?remote=unavailable").text)
        self.db.execute("UPDATE remote_posts SET reason='deleted' WHERE post_id='11'")
        self.assertEqual(self.client.get("/api/posts/11").json["post"]["remoteState"], "deleted")
        self.assertEqual(self.client.get("/api/accounts/42").json["account"]["unavailablePosts"], 1)
