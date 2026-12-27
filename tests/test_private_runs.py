"""End-to-end account grants on a rollback-only database and offline provider."""

import os
import tempfile
from contextlib import contextmanager
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from test_private_fx import CODE, ORIGIN, post

from worker import private_fx as fx
from worker import private_runs as runs
from worker.api import app
from worker.database import connect


class AccountRuns(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.db.execute(
            "insert into targets(handle,source) values ('example','fxembed'),('second','fxembed')"
        )
        self.ids = [
            str(
                self.db.execute(
                    """insert into jobs(job_type,dedupe_key,payload,state,last_error_code)
            values ('timeline',%s,jsonb_build_object('handle',%s::text,'source','fxembed'),'paused','profile_protected')
            returning job_id""",
                    (n, n),
                ).fetchone()["job_id"]
            )
            for n in ["example", "second"]
        ]
        self.jid = self.ids[0]

        @contextmanager
        def transaction():
            with self.db.transaction():
                yield self.db

        self.enterContext(patch("worker.api.connect", transaction))
        self.enterContext(patch.object(fx, "connect", transaction))
        self.enterContext(patch.dict(os.environ, {"ARCHIVE_PASSWORD": ""}))
        self.enterContext(
            patch.object(fx, "STATE", Path(self.enterContext(tempfile.TemporaryDirectory())))
        )
        fx.initialize()
        (fx.STATE / "access-code.txt").write_text(CODE)
        self.tag = self.enterContext(patch.object(fx, "session_tag", return_value="offline"))
        self.launch = self.enterContext(patch.object(fx, "launch"))
        self.launch.return_value = {
            "code": 200,
            "user": {"id": "42", "screen_name": "example", "protected": True},
        }
        self.client = app.test_client()

    def send(self, path, **body):
        return self.client.post("/api/private-fx/" + path, headers=ORIGIN, json=body)

    def login(self):
        r = self.send("login", accessCode=CODE)
        self.assertEqual(r.status_code, 200, r.json)
        self.assertTrue(r.json["authenticated"])
        self.assertNotIn(CODE, r.text)
        for flag in ["HttpOnly", "SameSite=Strict", "Path=/api/private-fx", "Max-Age=86400"]:
            self.assertIn(flag, r.headers["Set-Cookie"])

    def start(self):
        self.login()
        r = self.send("run", id=self.jid, action="profile", confirm=True, freeBinding=True)
        self.assertEqual(r.status_code, 202, r.json)
        self.launch.assert_not_called()

    def dashboard(self):
        return self.client.get("/api/crawl").json["privateFx"]

    def summary(self):
        return next(t for t in self.dashboard()["targets"] if t["id"] == self.jid)

    def advance(self):
        self.db.execute("""update private_fx_requests set started_at=started_at-interval '1 minute',
                     finished_at=finished_at-interval '1 minute'""")
        self.db.execute("update private_fx_runs set due_at=now()-interval '1 minute'")

    def test_one_login_one_confirmation_and_all_pages_without_browser(self):
        self.start()
        self.assertTrue(self.client.get("/api/private-fx/session").json["authenticated"])
        self.assertEqual(self.dashboard()["activeId"], self.jid)
        self.assertEqual(
            self.send("run", id=self.ids[1], action="profile", confirm=True).status_code, 409
        )
        runs.tick()
        self.assertEqual(self.dashboard()["used"], 0)
        self.assertEqual(self.summary()["authorId"], "42")
        runs.tick()
        self.launch.assert_called_once()
        self.advance()
        self.launch.return_value = {"code": 200, "results": [post()], "cursor": {"bottom": "next"}}
        runs.tick()
        self.assertEqual(self.summary()["saved"], 1)
        self.advance()
        self.launch.return_value = {"code": 200, "results": [post("12")]}
        runs.tick()
        self.assertEqual(self.summary()["run"]["state"], "done")
        self.assertEqual(self.summary()["run"]["pages"], 2)
        self.assertEqual(self.summary()["saved"], 2)
        self.assertEqual(self.dashboard()["used"], 2)
        self.assertIsNone(self.dashboard()["activeId"])
        self.assertEqual(self.launch.call_args.args[0]["cursor"], "next")
        runs.tick()
        self.assertEqual(self.launch.call_count, 3)

    def test_invalid_session_expiry_and_confirmation(self):
        self.assertEqual(self.send("login", accessCode="bad").status_code, 403)
        self.assertEqual(
            self.send("run", id=self.jid, action="profile", confirm=True).status_code, 401
        )
        self.login()
        self.assertEqual(
            self.send("run", id=self.jid, action="profile", confirm=False).status_code, 400
        )
        self.assertEqual(
            self.send("run", id=self.jid, action="profile", cursor="bad", confirm=True).status_code,
            400,
        )
        self.db.execute("update private_fx_admin set expires_at=now()-interval '1 minute'")
        self.assertFalse(self.client.get("/api/private-fx/session").json["authenticated"])
        self.assertEqual(
            self.send("run", id=self.jid, action="profile", confirm=True).status_code, 401
        )
        self.launch.assert_not_called()

    def test_stop_and_logout_do_not_resume(self):
        self.start()
        self.assertEqual(self.send("stop", id=self.jid).status_code, 200)
        runs.tick()
        self.assertEqual(self.summary()["run"]["state"], "stopped")
        self.assertEqual(
            self.send("run", id=self.jid, action="profile", confirm=True).status_code, 202
        )
        self.send("logout")
        self.assertFalse(self.client.get("/api/private-fx/session").json["authenticated"])
        runs.tick()
        self.assertIsNone(self.dashboard()["activeId"])
        self.launch.assert_not_called()

    def test_cancel_during_response_does_not_save_or_continue(self):
        self.start()

        def stop(payload):
            self.send("stop", id=self.jid)
            return {"code": 200, "user": {"id": "42", "screen_name": "example"}}

        self.launch.side_effect = stop
        runs.tick()
        self.assertIsNone(self.summary()["authorId"])
        self.assertEqual(self.summary()["run"]["state"], "stopped")
        self.advance()
        runs.tick()
        self.launch.assert_called_once()

    def test_rate_limit_and_account_change_end_permission(self):
        self.start()
        self.launch.return_value = {"code": 429}
        runs.tick()
        self.assertEqual(self.summary()["run"]["state"], "failed")
        self.assertEqual(self.dashboard()["bindingBlocked"], "rate")
        self.advance()
        runs.tick()
        self.launch.assert_called_once()

    def test_credential_change_stops_before_sending(self):
        self.start()
        self.tag.return_value = "other"
        runs.tick()
        self.assertEqual(self.summary()["run"]["state"], "failed")
        self.launch.assert_not_called()

    def test_only_explicit_first_page_route_failure_may_change_listing(self):
        self.start()
        runs.tick()
        self.advance()
        self.launch.return_value = {"code": 404, "reason": "route_not_found"}
        runs.tick()
        self.advance()
        self.launch.return_value = {
            "code": 200,
            "results": [post()],
            "cursor": {"bottom": "second"},
        }
        runs.tick()
        self.assertEqual(self.launch.call_args.args[0]["listing"], "statuses")
        self.advance()
        self.launch.return_value = {"code": 404}
        runs.tick()
        self.assertEqual(self.launch.call_args.args[0]["listing"], "statuses")
        self.assertEqual(self.summary()["run"]["state"], "failed")
        self.assertEqual(self.launch.call_count, 4)

    def test_quota_wait_and_resume_use_the_same_account(self):
        self.start()
        runs.tick()
        self.advance()
        self.db.execute(
            """insert into private_fx_requests(job_id,session_tag,result,started_at)
            select %s,'other','ok',clock_timestamp()-interval '10 seconds' from generate_series(1,25)""",
            (self.jid,),
        )
        runs.tick()
        self.assertEqual(self.summary()["run"]["state"], "waiting")
        self.assertIsNotNone(self.summary()["run"]["nextAt"])
        self.launch.assert_called_once()
        self.advance()
        self.launch.return_value = {"code": 200, "results": [post()]}
        runs.tick()
        self.assertEqual(self.summary()["run"]["state"], "done")
        self.assertEqual(self.launch.call_args.args[0]["target"], "id:42")

    def test_single_post_grant_never_becomes_a_timeline(self):
        self.login()
        self.jid = str(
            self.db.execute("""insert into jobs(job_type,dedupe_key,payload,state,last_error_code)
            values ('status','one','{"id":"11","source":"fxembed"}','paused','post_protected')
            returning job_id""").fetchone()["job_id"]
        )
        self.assertEqual(
            self.send("run", id=self.jid, action="status", confirm=True).status_code, 202
        )
        self.launch.return_value = {"code": 200, "status": post(), "cursor": {"bottom": "ignore"}}
        runs.tick()
        self.advance()
        runs.tick()
        self.launch.assert_called_once_with({"kind": "status", "target": "11"})
        self.assertEqual(self.summary()["run"]["state"], "done")

    def test_lost_eligibility_while_waiting_releases_the_active_slot(self):
        self.start()
        self.db.execute("update private_fx_runs set due_at=clock_timestamp()+interval '2 hours'")
        self.db.execute("update targets set state='disabled' where handle='example'")
        runs.tick()
        self.launch.assert_not_called()
        self.assertIsNone(self.dashboard()["activeId"])

    def test_route_404_without_evidence_does_not_retry(self):
        self.start()
        runs.tick()
        self.advance()
        self.launch.return_value = {"code": 404}
        runs.tick()
        self.advance()
        runs.tick()
        self.assertEqual(self.launch.call_count, 2)
        self.assertEqual(self.summary()["run"]["state"], "failed")

    def test_initial_login_is_bound_to_origin_and_management_code(self):
        self.login()
        self.assertFalse(
            self.client.get("/api/private-fx/session", base_url="http://localhost:3000").json[
                "authenticated"
            ]
        )
        (fx.STATE / "access-code.txt").write_text("x" * 32)
        self.assertFalse(self.client.get("/api/private-fx/session").json["authenticated"])
        self.launch.assert_not_called()
