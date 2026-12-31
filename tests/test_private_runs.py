"""End-to-end account grants on a rollback-only database and offline provider."""

import os
import tempfile
from contextlib import contextmanager
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import psycopg
from test_private_fx import ORIGIN, personal_limit, post, site_admin

from worker import private_fx as fx
from worker import private_runs as runs
from worker import site_auth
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
        self.enterContext(patch.object(site_auth, "connect", transaction))
        self.enterContext(
            patch.dict(os.environ, ARCHIVE_PASSWORD="", ARCHIVE_REQUIRE_LOGIN="1", ARCHIVE_API_SOCKET="")
        )
        self.enterContext(
            patch.object(fx, "STATE", Path(self.enterContext(tempfile.TemporaryDirectory())))
        )
        fx.initialize()
        self.tag = self.enterContext(patch.object(fx, "session_tag", return_value="offline"))
        self.launch = self.enterContext(patch.object(fx, "launch"))
        self.launch.return_value = {
            "code": 200,
            "user": {"id": "42", "screen_name": "example", "protected": True},
        }
        self.client = app.test_client()
        self.admin_id = site_admin(self.db, self.client)

    def send(self, path, **body):
        return self.client.post(
            "/api/private-fx/" + path,
            headers={**ORIGIN, "X-Archive-User": str(self.admin_id)},
            json=body,
        )

    def start(self):
        r = self.send("run", id=self.jid, action="profile", confirm=True, freeBinding=True)
        self.assertEqual(r.status_code, 202, r.json)
        self.launch.assert_not_called()
        self.assertIsInstance(r.json["runId"], str)
        self.assertEqual(r.json["runId"], self.summary()["run"]["runId"])
        return r.json["runId"]

    def dashboard(self):
        return self.client.get("/api/crawl").json["privateFx"]

    def summary(self):
        return next(t for t in self.dashboard()["targets"] if t["id"] == self.jid)

    def denied_subject(self):
        self.db.execute(
            """UPDATE jobs SET last_error_code='sources_forbidden',payload=payload||
                jsonb_build_object('publicReview',jsonb_build_object(
                   'job',job_id,'tried',array['fxembed','fxembed_pool'],
                   'denied',array['fxembed','fxembed_pool']))
               WHERE job_id=%s""",
            (self.jid,),
        )

    def test_consensus_is_a_manual_review_not_a_protected_account_or_automatic_grant(self):
        self.denied_subject()
        report = self.client.get("/api/crawl?filter=paused").json
        self.assertNotIn(self.jid, [job["id"] for job in report["jobs"]])
        item = self.summary()
        self.assertEqual(item["reason"], "sources_forbidden")
        self.assertTrue(item["canRetryPublic"])
        self.assertIsNone(item["run"])
        runs.tick()
        request = {"id": self.jid, "action": "profile", "confirm": True, "freeBinding": True}
        for extra in ({}, {"reviewedAt": "2020-01-01"}):
            self.assertEqual(self.send("run", **request, **extra).status_code, 409)
        self.launch.assert_not_called()
        self.assertEqual(self.dashboard()["used"], 0)
        response = self.send("run", **request, reviewedAt=item["observedAt"])
        self.assertEqual(response.status_code, 202, response.json)
        self.assertFalse(self.summary()["canRetryPublic"])
        self.launch.return_value = {"code": 200, "user": {"id": "42", "screen_name": "example"}}
        runs.tick()
        self.launch.assert_called_once()
        self.assertFalse(self.summary()["author"]["protected"])
        self.assertEqual(self.send("stop", id=self.jid).status_code, 200)
        self.assertFalse(self.summary()["canRetryPublic"])

    def test_disabling_a_reviewed_account_stops_a_queued_grant(self):
        self.denied_subject()
        item = self.summary()
        response = self.send(
            "run", id=self.jid, action="profile", confirm=True,
            freeBinding=True, reviewedAt=item["observedAt"],
        )
        self.assertEqual(response.status_code, 202)
        self.db.execute("UPDATE targets SET state='disabled' WHERE handle='example'")
        runs.tick()
        self.launch.assert_not_called()
        self.assertNotIn(self.jid, [t["id"] for t in self.dashboard()["targets"]])

    def advance(self):
        self.db.execute("""update private_fx_requests set started_at=started_at-interval '1 minute',
                     finished_at=finished_at-interval '1 minute'""")
        self.db.execute("update private_fx_runs set due_at=now()-interval '1 minute'")

    def test_one_login_one_confirmation_and_all_pages_without_browser(self):
        self.start()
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

    def test_site_login_is_required_and_legacy_code_cannot_authorize(self):
        for path in ("login", "logout"):
            self.assertEqual(self.send(path, accessCode="obsolete").status_code, 404)
        self.assertEqual(self.client.get("/api/private-fx/session").status_code, 404)
        body = {"id": self.jid, "action": "profile", "confirm": True}
        for extra in ({"confirm": False}, {"cursor": "bad"}, {"accessCode": "obsolete"}):
            self.assertEqual(self.send("run", **(body | extra)).status_code, 400)
        self.db.execute("UPDATE site_users SET role='user' WHERE id=%s", (self.admin_id,))
        self.assertEqual(self.send("run", **body).status_code, 403)
        self.db.execute("UPDATE site_sessions SET expires_at=now()-interval '1 minute'")
        self.assertEqual(self.send("run", **body).status_code, 401)
        self.launch.assert_not_called()

    def test_site_logout_preserves_explicit_grant_and_old_tab_cannot_stop(self):
        first = self.start()
        self.assertEqual(self.send("stop", id=self.jid).status_code, 200)
        runs.tick()
        self.launch.assert_not_called()
        second = self.start()
        self.assertNotEqual(first, second)
        self.assertEqual(self.client.post("/api/auth/logout", json={}, headers=ORIGIN).status_code, 200)
        self.assertEqual(self.send("stop", id=self.jid).status_code, 401)
        runs.tick()
        self.launch.assert_called_once()
        other = site_admin(self.db, self.client)
        self.assertEqual(self.send("stop", id=self.jid).status_code, 409)
        self.admin_id = other
        self.assertEqual(self.summary()["run"]["runId"], second)
        self.assertEqual(self.send("stop", id=self.jid).status_code, 200)

    def test_production_grant_requires_the_configured_https_origin(self):
        origin = "https://archive.example.test"
        self.enterContext(patch.dict(os.environ, ARCHIVE_PUBLIC_ORIGIN=origin, ARCHIVE_PRODUCTION="1"))
        self.client.set_cookie(
            "xarchive_session",
            self.client.get_cookie("xarchive_session").value,
            domain="archive.example.test",
            secure=True,
        )

        def request(base, source):
            return self.client.post(
                "/api/private-fx/run",
                base_url=base,
                headers={"Origin": source, "X-Archive-User": str(self.admin_id)},
                json={"id": self.jid, "action": "profile", "confirm": True},
            )

        self.assertEqual(request(origin, "https://other.test").status_code, 403)
        self.assertEqual(request(origin, "http://localhost").status_code, 403)
        self.assertEqual(request("http://archive.example.test", origin).status_code, 403)
        with patch.dict(os.environ, ARCHIVE_PRODUCTION="0"):
            self.assertEqual(request(origin, origin).status_code, 403)
        accepted = request(origin, origin)
        self.assertEqual(accepted.status_code, 202, accepted.json)
        self.assertEqual(accepted.json["runId"], self.summary()["run"]["runId"])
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

    def test_rate_limit_keeps_grant_without_sending_another_request(self):
        self.start()
        self.launch.return_value = {"code": 429}
        runs.tick()
        self.assertEqual(self.summary()["run"]["state"], "retry")
        self.assertTrue(
            self.db.execute(
                "select due_at >= now()+interval '24 hours' as paused from private_fx_runs"
            ).fetchone()["paused"]
        )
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

    def respond(self, response):
        self.advance()
        self.launch.return_value = response
        runs.tick()
        return self.launch.call_args.args[0]

    def test_compatible_reply_listing_before_using_the_post_list(self):
        self.start()
        runs.tick()
        missing = {"code": 404, "reason": "route_not_found"}
        self.respond(missing)
        runs.tick()
        self.assertEqual(self.launch.call_count, 2)  # a switch is a separate reservation
        wire = self.respond({"code": 200, "results": [post()], "cursor": {"bottom": "b"}})
        self.assertEqual(wire["listing"], "profile_replies")
        self.assertNotIn("cursor", wire)
        self.assertEqual(self.respond({"code": 404})["cursor"], "b")
        self.assertEqual(self.summary()["run"]["state"], "retry")
        wire = self.respond({"code": 200, "results": [post("12")]})
        self.assertEqual(wire["listing"], "profile_replies")
        self.assertEqual(self.summary()["saved"], 2)
        self.assertEqual(self.summary()["run"]["state"], "done")
        self.assertEqual(self.dashboard()["used"], 4)

    def test_binding_handoff_preserves_handle_and_only_first_attempt_is_free(self):
        self.start()
        self.respond({"code": 404, "reason": "route_not_found"})
        self.assertEqual(self.summary()["run"]["state"], "retry")
        self.assertEqual(self.dashboard()["used"], 0)
        profile = self.respond({"code": 200, "user": {"id": "42", "screen_name": "example"}})
        self.assertEqual(
            profile, {"kind": "profile", "target": "example", "listing": "profile_result"}
        )
        self.assertEqual(self.dashboard()["used"], 1)
        self.assertEqual(
            self.respond({"code": 200, "results": [post()]}),
            {"kind": "timeline", "target": "id:42"},
        )
        self.assertEqual(self.dashboard()["used"], 2)

    def repost(self, rid="77"):
        return {
            "id": rid,
            "type": "repost",
            "created_timestamp": 1716500022,
            "author": {"id": "42", "screen_name": "example", "protected": True},
            "original": {
                "id": "601",
                "text": "public excerpt",
                "created_timestamp": 1716500000,
                "author": {
                    "id": "602",
                    "screen_name": "writer",
                    "name": "Original author",
                    "protected": False,
                    "avatar_url": "https://pbs.twimg.com/profile_images/123/public_normal.jpg",
                },
                "media": {
                    "all": [{"type": "photo", "url": "https://pbs.twimg.com/media/sample.jpg"}]
                },
            },
        }

    def start_reposts(self):
        result = self.send(
            "run",
            id=self.jid,
            action="profile",
            confirm=True,
            freeBinding=True,
            includeReposts=True,
        )
        self.assertEqual(result.status_code, 202, result.json)
        self.launch.return_value["user"]["statuses"] = 0
        runs.tick()
        self.assertEqual(self.summary()["run"]["state"], "queued")

    def test_live_policy_narrows_the_existing_grant_without_replaying_or_changing_routes(self):
        self.start_reposts()
        self.respond({"code": 404, "reason": "route_not_found"})
        self.page("a", "content", [self.repost()])
        before = self.summary()
        self.db.execute("""UPDATE targets SET capture_policy='{"repost":false}' WHERE handle='example'""")
        wire = self.respond({
            "code": 200, "results": [], "pageState": "filtered",
            "filterKind": "reposts", "cursor": {"bottom": "b"},
        })
        self.assertEqual(wire, {"kind": "timeline", "target": "id:42", "listing": "profile_replies", "cursor": "a"})
        item = self.summary()
        self.assertEqual(item["run"]["runId"], before["run"]["runId"])
        self.assertEqual(item["capturePolicy"], {"repost": False})
        self.assertFalse(item["includeReposts"])
        self.assertTrue(item["run"]["includeReposts"])
        self.assertEqual(item["run"]["noGrowthPages"], 1)
        self.assertEqual(item["saved"], 1)
        self.page("c", "content", [post("95")])
        self.assertEqual(self.launch.call_args.args[0]["cursor"], "b")
        self.assertEqual(self.summary()["saved"], 2)
        self.assertEqual(self.summary()["run"]["noGrowthPages"], 0)

    def test_private_policy_has_no_implicit_authorization(self):
        self.db.execute("""UPDATE targets SET capture_policy='{"original":false,"reply":false}'
                         WHERE handle='example'""")
        self.assertEqual(self.send("run", id=self.jid, action="profile", confirm=True).status_code, 409)
        self.launch.assert_not_called()
        self.start_reposts()
        self.assertTrue(self.summary()["includeReposts"])

    def change_policy(self, policy, handle="example"):
        result = self.client.post(
            f"/api/targets/{handle}/policy",
            headers={**ORIGIN, "X-Archive-User": str(self.admin_id)},
            json={"strategy": policy},
        )
        self.assertEqual(result.status_code, 200, result.json)

    def test_policy_change_restarts_only_this_active_job_without_a_second_grant(self):
        self.start_reposts()
        self.page("a", "content", [self.repost()])
        self.advance()
        self.db.execute("""UPDATE private_fx_runs SET state='waiting',due_at=now()+interval '4 minutes',
                         page_tag='reposts',repeats=15""")
        before = self.summary()["run"]
        self.change_policy({})
        self.change_policy({"repost": False}, "second")
        self.assertEqual(self.summary()["run"], before)
        self.change_policy({"repost": False})
        after = self.summary()["run"]
        self.assertEqual(after["runId"], before["runId"])
        self.assertEqual(after["state"], "queued")
        self.assertIn("重启", after["message"])
        self.launch.return_value = {"code": 200, "results": [post("95")], "cursor": {"bottom": "b"}}
        runs.tick()
        wire = self.launch.call_args.args[0]
        self.assertEqual(wire["cursor"], "a")
        self.assertNotIn("includeReposts", wire)
        self.assertEqual(self.summary()["saved"], 2)
        self.assertEqual(self.send("stop", id=self.jid).status_code, 200)
        self.change_policy({})
        self.assertEqual(self.summary()["run"]["state"], "stopped")

    def test_inflight_policy_change_saves_only_allowed_items_before_restarting(self):
        self.start_reposts()
        self.page("a", "content", [self.repost()])
        self.advance()

        def narrow(wire):
            self.assertTrue(wire["includeReposts"])
            self.change_policy({"repost": False})
            return {"code": 200, "results": [self.repost("78"), post("95")], "cursor": {"bottom": "b"}}

        with patch.object(fx, "launch", side_effect=narrow):
            runs.tick()
        item = self.summary()
        self.assertEqual(item["saved"], 2)
        self.assertEqual(item["run"]["state"], "queued")
        self.assertIn("重启", item["run"]["message"])
        wire = self.respond({"code": 200, "results": [post("96")]})
        self.assertEqual(wire["cursor"], "b")
        self.assertNotIn("includeReposts", wire)
        self.assertEqual(self.summary()["saved"], 3)

    def test_restart_never_expands_a_grant_or_shortens_a_provider_pause(self):
        self.change_policy({"repost": False})
        denied = self.send("run", id=self.jid, action="profile", includeReposts=True, confirm=True)
        self.assertEqual(denied.status_code, 409)
        self.start()
        runs.tick()
        self.change_policy({})
        wire = self.respond({"code": 429, "retryAfter": 300})
        self.assertNotIn("includeReposts", wire)
        before = self.summary()["run"]
        self.assertEqual(before["state"], "retry")
        self.change_policy({"reply": False})
        calls = self.launch.call_count
        runs.tick()
        self.assertEqual(self.summary()["run"], before)
        self.assertEqual(self.launch.call_count, calls)

    def test_private_dry_pages_slow_down_then_resume_automatically_from_last_cursor(self):
        self.start()
        runs.tick()
        self.page("a", "content", [post("95")])
        for i in range(16):
            self.respond({
                "code": 200, "results": [], "pageState": "filtered",
                "filterKind": "reposts", "cursor": {"bottom": "r" + str(i)},
            })
        item = self.summary()
        self.assertEqual(item["run"]["state"], "waiting")
        self.assertEqual(item["run"]["noGrowthPages"], 16)
        self.assertIsNotNone(item["run"]["nextAt"])
        self.assertTrue(self.db.execute(
            """SELECT due_at<=now()+interval '15 seconds' AS paced
               FROM private_fx_runs WHERE job_id=%s""", (self.jid,)
        ).fetchone()["paced"])
        self.assertEqual(item["run"]["retries"], 0)
        calls = self.launch.call_count
        self.db.execute("""UPDATE private_fx_requests SET started_at=now()-interval '1 minute',
                          finished_at=now()-interval '1 minute'""")
        runs.tick()
        self.assertEqual(self.launch.call_count, calls)
        self.page("tail", "content", [post("96")])
        self.assertEqual(self.launch.call_args.args[0]["cursor"], "r15")
        self.assertEqual(self.summary()["run"]["state"], "queued")
        self.assertEqual(self.summary()["run"]["noGrowthPages"], 0)
        self.assertEqual(self.summary()["saved"], 2)

    def test_distinct_private_pages_with_no_new_records_only_yield_briefly(self):
        self.start()
        runs.tick()
        self.page("a", "content", [post("95"), post("96")])
        # Replay cumulative totals, interspersed with failures which must
        # neither count as pages nor reset this grant's no-growth streak.
        previous = 0
        for pages, seconds, pid in ((32, 12, "95"), (96, 12, "96")):
            self.db.execute(
                """INSERT INTO private_fx_requests(job_id,session_tag,result,saved)
                   SELECT %s,'offline',CASE WHEN i%%2=0 THEN 'ok' ELSE 'failed' END,
                     CASE WHEN i%%2=0 THEN 2 ELSE 0 END FROM generate_series(1,%s) i""",
                (self.jid, (pages - previous - 1) * 2),
            )
            self.db.execute("UPDATE private_fx_runs SET pages=%s", (pages,))
            # Distinct IDs exercise the no-growth rule, not the separate
            # protection against an upstream repeating the exact same page.
            self.page(str(pages), "content", [post(pid)])
            previous = pages
            run = self.summary()["run"]
            self.assertEqual(run["state"], "waiting")
            self.assertEqual(run["noGrowthPages"], pages)
            delay = self.db.execute(
                "SELECT extract(epoch FROM due_at-changed_at) AS seconds FROM private_fx_runs"
            ).fetchone()["seconds"]
            self.assertAlmostEqual(float(delay), seconds, delta=1)

    def test_repost_mode_keeps_the_owner_above_a_single_canonical_original(self):
        self.start_reposts()
        data = {"code": 200, "results": [self.repost(), self.repost()]}
        self.assertTrue(self.respond(data)["includeReposts"])
        self.assertEqual(self.summary()["run"]["state"], "done")
        self.assertEqual(self.summary()["saved"], 1)
        self.assertTrue(self.summary()["includeReposts"])
        rows = self.client.get("/api/feed?owner=42&kind=repost").json["posts"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], "601")
        self.assertEqual(rows[0]["owner"]["id"], "42")
        self.assertEqual(rows[0]["author"]["id"], "602")
        self.assertEqual(rows[0]["author"]["name"], "Original author")
        self.assertEqual(rows[0]["author"]["handle"], "writer")
        self.assertNotEqual(rows[0]["createdAt"], rows[0]["eventAt"])
        self.assertEqual(rows[0]["text"], "public excerpt")
        self.assertEqual(len(rows[0]["media"]), 1)
        self.assertIsNone(self.db.execute("SELECT FROM posts WHERE post_id='77'").fetchone())
        self.assertIsNone(self.db.execute("SELECT FROM targets WHERE user_id='602'").fetchone())
        self.assertIsNotNone(
            self.db.execute("SELECT FROM profile_assets WHERE user_id='602'").fetchone()
        )
        self.assertFalse(
            self.db.execute("SELECT public_post_locked('601','602') AS locked").fetchone()["locked"]
        )
        self.assertEqual(self.client.get("/api/feed?owner=42&kind=original").json["posts"], [])
        self.assertEqual(self.client.get("/api/feed?owner=602").json["posts"], [])
        self.assertEqual(self.summary()["lastResult"], "ok")

    def seed_old_repost(self, rid="77"):
        from worker.ingest import ingest_page

        owner = {"id": "42", "handle": "example"}
        old = {
            "id": rid,
            "eventId": rid,
            "kind": "repost",
            "owner": owner,
            "author": owner,
            "text": "转自 @writer\nold text https://t.co/photo",
            "media": [{"kind": "image", "url": "https://pbs.twimg.com/media/sample.jpg?name=orig"}],
        }
        ingest_page(self.db, {"posts": [old]}, "fxembed", endpoint="fxembed-session")
        self.db.execute("INSERT INTO private_fx_items VALUES (%s,%s)", (self.jid, rid))

    def test_one_grant_revisits_old_reposts_once_then_resumes_without_looping(self):
        self.start_reposts()
        self.page("old-tail", "content", [post()])
        self.seed_old_repost()
        self.seed_old_repost("78")
        self.send("stop", id=self.jid)
        self.assertEqual(self.summary()["repostsToRepair"], 2)
        self.assertEqual(
            self.send(
                "run", id=self.jid, action="next", confirm=True, includeReposts=True
            ).status_code,
            202,
        )
        wire = self.respond(
            {"code": 200, "results": [self.repost()], "cursor": {"bottom": "repair-tail"}}
        )
        self.assertNotIn("cursor", wire)
        self.assertTrue(wire["includeReposts"])
        self.assertEqual(self.summary()["saved"], 3)
        self.assertEqual(self.summary()["repostsToRepair"], 0)
        self.send("stop", id=self.jid)
        self.assertEqual(
            self.send(
                "run", id=self.jid, action="next", confirm=True, includeReposts=True
            ).status_code,
            202,
        )
        wire = self.respond({"code": 200, "results": [self.repost("78")]})
        self.assertEqual(wire["cursor"], "repair-tail")
        self.assertEqual(self.summary()["saved"], 3)
        rows = self.client.get("/api/feed?owner=42&kind=repost").json["posts"]
        self.assertEqual([row["id"] for row in rows], ["601", "601"])
        self.assertTrue(all(row["author"]["name"] == "Original author" for row in rows))
        self.assertTrue(all(row["text"] == "public excerpt" for row in rows))

    def test_local_repair_requires_source_media_link_and_exact_author(self):
        from worker.ingest import ingest_page
        from worker.private_reposts import reconcile

        self.start_reposts()
        self.seed_old_repost()
        self.seed_old_repost("78")
        self.seed_old_repost("79")
        original = self.repost()["original"]
        original["raw_text"] = {
            "facets": [
                {
                    "type": "media",
                    "original": "https://t.co/photo",
                    "replacement": "https://x.com/writer/status/601/photo/1",
                }
            ]
        }
        item = fx.convert(original, False)[0]
        ingest_page(self.db, {"posts": [item]}, "fxembed", endpoint="fxembed-v2-profile-media")
        self.db.execute(
            "UPDATE post_versions SET full_text='转自 @another' || chr(10) || 'old text https://t.co/photo' WHERE post_id='78'"
        )
        self.db.execute(
            """UPDATE post_versions SET full_text=replace(full_text, 't.co/photo', 't.co/other')
               WHERE post_id='79'"""
        )
        self.assertEqual(reconcile(self.db, int(self.jid)), 1)
        self.assertEqual(reconcile(self.db, int(self.jid)), 0)
        rows = self.client.get("/api/feed?owner=42&kind=repost").json["posts"]
        self.assertEqual(sorted(r["id"] for r in rows), ["601", "78", "79"])
        self.assertEqual(
            self.db.execute("SELECT count(*) n FROM post_versions WHERE post_id='601'").fetchone()[
                "n"
            ],
            1,
        )
        self.assertEqual(self.summary()["saved"], 3)

    def test_existing_post_does_not_get_a_second_body_version_or_download_from_reposts(self):
        from worker.ingest import ingest_page

        self.start_reposts()
        ingest_page(
            self.db,
            {
                "posts": [
                    {
                        "id": "601",
                        "author": {"id": "602", "handle": "writer", "name": "Existing"},
                        "text": "complete public post",
                        "media": [
                            {"kind": "image", "url": "https://pbs.twimg.com/media/original.jpg"}
                        ],
                    }
                ]
            },
        )
        self.page("more", "content", [self.repost()])
        self.respond({"code": 200, "results": [self.repost(), self.repost("78")]})
        rows = self.client.get("/api/feed?owner=42&kind=repost").json["posts"]
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(row["text"], "complete public post")
            self.assertEqual(row["author"]["name"], "Existing")
            self.assertEqual(row["id"], "601")
        self.assertEqual(rows[0]["media"], rows[1]["media"])
        self.assertEqual(self.summary()["saved"], 2)
        self.assertEqual(
            self.db.execute("SELECT count(*) n FROM post_versions WHERE post_id='601'").fetchone()[
                "n"
            ],
            1,
        )
        self.assertEqual(
            self.db.execute(
                "SELECT count(*) n FROM captured_items WHERE post_id='601' AND body->>'text' IS NOT NULL"
            ).fetchone()["n"],
            1,
        )
        self.assertIsNone(
            self.db.execute("SELECT FROM posts WHERE post_id IN ('77','78')").fetchone()
        )
        self.assertIsNone(
            self.db.execute(
                "SELECT FROM source_records WHERE body::text LIKE '%public excerpt%'"
            ).fetchone()
        )
        self.assertEqual(
            self.db.execute(
                "SELECT count(*) n FROM jobs WHERE job_type='download' AND payload->>'post'='601'"
            ).fetchone()["n"],
            1,
        )

    def test_a_shared_post_with_missing_author_details_is_enriched_without_another_copy(self):
        from worker.ingest import ingest_page

        self.start_reposts()
        ingest_page(
            self.db, {"posts": [{"id": "601", "text": "full original", "author": {"id": "602"}}]}
        )
        self.respond({"code": 200, "results": [self.repost()]})
        row = self.client.get("/api/feed?owner=42&kind=repost").json["posts"][0]
        self.assertEqual(row["author"]["handle"], "writer")
        self.assertEqual(row["author"]["name"], "Original author")
        self.assertEqual(row["text"], "full original")
        self.assertTrue(row["createdAt"])
        self.assertNotEqual(row["createdAt"], row["eventAt"])
        self.assertTrue(
            self.db.execute("SELECT 1 FROM profile_assets WHERE user_id='602'").fetchone()
        )
        self.assertEqual(
            self.db.execute("SELECT count(*) n FROM post_versions WHERE post_id='601'").fetchone()[
                "n"
            ],
            1,
        )

    def test_repost_placeholder_links_to_confirmed_original_without_losing_marks(self):
        self.start_reposts()
        self.page("more", "content", [{**self.repost(), "original": None}])
        self.db.execute("UPDATE marks SET liked=true WHERE post_id='77'")
        self.db.execute(
            "INSERT INTO site_marks(owner_id, post_id, bookmarked) VALUES (%s,'77',true)",
            (self.admin_id,),
        )
        self.respond({"code": 200, "results": [self.repost()]})
        self.assertEqual(self.summary()["saved"], 1)
        rows = self.client.get("/api/feed?owner=42&kind=repost").json["posts"]
        self.assertEqual([row["id"] for row in rows], ["601"])
        self.assertEqual(rows[0]["author"]["id"], "602")
        self.assertTrue(
            self.db.execute("SELECT liked FROM marks WHERE post_id='601'").fetchone()["liked"]
        )
        self.assertTrue(
            self.db.execute(
                "SELECT bookmarked FROM site_marks WHERE post_id='601' AND owner_id=%s",
                (self.admin_id,),
            ).fetchone()["bookmarked"]
        )

    def test_repost_mode_omits_private_excluded_and_unavailable_originals(self):
        self.start_reposts()
        hidden = self.repost()
        hidden["original"]["author"]["protected"] = True
        excluded = self.repost("78")
        self.db.execute("INSERT INTO exclusions(post_id) VALUES ('601')")
        missing = {**self.repost("79"), "original": None}
        wrong = {**self.repost("80"), "author": {"id": "43", "screen_name": "example"}}
        self.respond({"code": 200, "results": [hidden, excluded, missing, wrong]})
        self.assertEqual(self.summary()["saved"], 3)
        rows = self.client.get("/api/feed?owner=42&kind=repost").json["posts"]
        self.assertEqual({r["id"] for r in rows}, {"77", "78", "79"})
        for row in rows:
            self.assertNotIn("writer", row["text"])
            self.assertNotIn("public excerpt", row["text"])
            self.assertEqual(row["media"], [])
        self.assertIsNone(
            self.db.execute(
                "SELECT FROM source_records WHERE body::text LIKE '%public excerpt%'"
            ).fetchone()
        )

    def test_repost_disabled_does_not_admit_wrapper_rows_or_originals(self):
        self.start()
        runs.tick()
        self.respond({"code": 200, "results": [post(), self.repost()]})
        self.assertEqual(self.summary()["saved"], 1)
        self.assertIsNone(
            self.db.execute("SELECT FROM posts WHERE post_id IN ('77','601')").fetchone()
        )

    def test_explicit_zero_profile_finishes_without_a_timeline_request(self):
        self.start()
        self.launch.return_value["user"]["statuses"] = 0
        runs.tick()
        run = self.summary()["run"]
        self.assertEqual(run["state"], "done")
        self.assertIn("0", run["message"])
        self.assertIsNone(run["nextAt"])
        self.advance()
        runs.tick()
        self.launch.assert_called_once()

    def test_conflicting_pin_does_not_skip_visible_posts(self):
        self.start()
        self.launch.return_value["user"].update(
            statuses=0, pinned_tweet_ids_str=["12"]
        )
        runs.tick()
        self.assertEqual(self.summary()["run"]["state"], "queued")
        self.respond({"code": 200, "results": [post("12")]})
        self.assertEqual(self.summary()["saved"], 1)

    def test_blank_heads_finish_without_claiming_no_posts_ever_existed(self):
        self.start()
        runs.tick()
        self.respond({"code": 404, "reason": "route_not_found"})
        for _ in range(6):
            self.respond({"code": 200, "results": [], "pageState": "end"})
        self.assertEqual(self.summary()["run"]["state"], "done")
        self.assertFalse(self.summary()["run"]["partial"])
        self.assertIn("未返回", self.summary()["run"]["message"])
        self.advance()
        runs.tick()
        self.assertEqual(self.launch.call_count, 8)

    def test_recheck_after_posts_recovers_independent_reply_cursor_and_merges(self):
        self.start()
        runs.tick()
        self.respond({"code": 200, "results": [post()], "cursor": {"bottom": "reply-p2"}})
        self.assertEqual(self.respond({"code": 503})["cursor"], "reply-p2")
        alt = self.respond({"code": 404, "reason": "route_not_found"})
        self.assertNotIn("cursor", alt)
        self.assertEqual(alt["listing"], "profile_replies")
        posts = self.respond({"code": 200, "results": [post("12")]})
        self.assertEqual(posts["listing"], "statuses")
        self.assertNotIn("cursor", posts)
        self.assertEqual(self.summary()["run"]["state"], "retry")
        self.assertTrue(self.summary()["run"]["rechecking"])
        resumed = self.respond({"code": 200, "results": [post("12"), post("13")]})
        self.assertEqual(resumed, {"kind": "timeline", "target": "id:42", "cursor": "reply-p2"})
        self.assertEqual(self.summary()["run"]["state"], "done")
        self.assertEqual(self.summary()["saved"], 3)
        self.assertEqual(self.dashboard()["used"], 5)

    def test_disabling_articles_skips_both_private_fallbacks(self):
        self.change_policy({"article": False})
        self.start()
        runs.tick()
        missing = {"code": 404, "reason": "route_not_found"}
        for route in ("replies", "profile_replies", "statuses", "profile_statuses"):
            self.assertEqual(self.respond(missing).get("listing", "replies"), route)
        self.assertEqual(self.respond({"code": 200, "results": [post()]})["listing"], "media")
        self.assertEqual(self.summary()["run"]["state"], "retry")
        self.assertNotIn("listing", self.respond(missing))

    def test_private_without_replies_uses_posts_and_does_not_schedule_five_minute_recheck(self):
        self.change_policy({"reply": False})
        self.start()
        runs.tick()
        wire = self.respond({"code": 200, "results": [post()]})
        self.assertEqual(wire.get("listing"), "statuses")
        self.assertEqual(self.summary()["run"]["state"], "done")
        self.assertEqual(self.summary()["saved"], 1)
        self.assertEqual(self.launch.call_count, 2)

    def test_disabled_private_cursor_is_parked_before_resuming_a_grant(self):
        self.start()
        runs.tick()
        self.respond({"code": 200, "results": [post()], "cursor": {"bottom": "replies-token"}})
        self.assertEqual(self.send("stop", id=self.jid).status_code, 200)
        settings = fx.source_registry.validate({"version": 1, "sources": [
            {"id": "private", "operations": ["statuses"]}
        ]})
        with patch.object(fx.source_registry, "installed", return_value=settings):
            result = self.send("run", id=self.jid, action="next", confirm=True)
            self.assertEqual(result.status_code, 202, result.json)
            wire = self.respond({"code": 200, "results": [post("22")]})
            self.assertEqual(wire.get("listing"), "statuses")
            self.assertNotIn("cursor", wire)
            self.assertEqual(self.summary()["run"]["state"], "done")
            parked = self.db.execute("SELECT parked FROM private_fx_progress WHERE job_id=%s", (self.jid,))
            self.assertEqual(parked.fetchone()["parked"]["replies"]["cursor"], "replies-token")

    def test_disabled_list_only_source_rejects_before_spending_a_profile_read(self):
        settings = fx.source_registry.validate({"version": 1, "sources": [
            {"id": "private", "operations": ["profile"]}
        ]})
        with patch.object(fx.source_registry, "installed", return_value=settings):
            response = self.send("run", id=self.jid, action="profile", confirm=True, freeBinding=True)
            self.assertEqual(response.status_code, 409)
            self.launch.assert_not_called()
            self.assertIsNone(self.db.execute("SELECT FROM private_fx_runs").fetchone())

    def test_article_only_private_grant_uses_article_endpoints_and_stops(self):
        self.change_policy({"original": False, "reply": False, "repost": False, "article": True})
        self.start()
        runs.tick()
        self.assertEqual(self.respond({"code": 500})["listing"], "articles")
        self.assertEqual(self.respond({"code": 200, "results": [post()]})["listing"], "profile_articles")
        self.assertEqual(self.summary()["run"]["state"], "done")
        self.assertEqual(self.summary()["saved"], 0)
        self.assertFalse(self.summary()["run"]["partial"])

    def test_live_article_toggle_never_sends_a_parked_cursor_to_the_wrong_route(self):
        self.start()
        runs.tick()
        missing = {"code": 404, "reason": "route_not_found"}
        for _ in range(5):
            self.respond(missing)
        self.assertEqual(self.summary()["run"]["listing"], "articles")
        self.change_policy({"article": False})
        page = self.respond({"code": 200, "results": [post()]})
        self.assertEqual(page.get("listing", "replies"), "replies")
        self.assertFalse(page.get("cursor"))

    def test_degraded_media_and_article_scan_recovers_posts_then_only_missing_replies(self):
        self.start()
        runs.tick()
        missing = {"code": 404, "reason": "route_not_found"}
        for route in ("replies", "profile_replies", "statuses", "profile_statuses"):
            self.assertEqual(self.respond(missing).get("listing", "replies"), route)
        self.assertEqual(self.respond({"code": 200, "results": [post()]})["listing"], "media")
        self.assertEqual(self.respond({"code": 500})["listing"], "articles")
        self.assertEqual(
            self.respond({"code": 200, "results": [post("12")]})["listing"], "profile_articles"
        )
        self.assertNotIn("listing", self.respond(missing))
        self.assertEqual(self.respond(missing)["listing"], "profile_replies")
        self.assertEqual(self.summary()["saved"], 2)
        self.assertEqual(self.summary()["run"]["state"], "waiting")
        self.assertEqual(
            self.respond({"code": 200, "results": [post("13")]})["listing"], "statuses"
        )
        self.assertEqual(self.summary()["run"]["state"], "retry")
        self.assertTrue(self.summary()["run"]["partial"])
        runs.tick()
        self.assertEqual(self.launch.call_count, 11)
        self.assertNotIn("listing", self.respond(missing))
        self.assertEqual(self.respond(missing)["listing"], "profile_replies")
        self.assertEqual(self.summary()["run"]["state"], "retry")
        self.assertNotIn("listing", self.respond({"code": 200, "results": [post("14")]}))
        self.assertEqual(self.summary()["run"]["state"], "done")
        self.assertFalse(self.summary()["run"]["partial"])
        self.assertEqual(self.summary()["saved"], 4)

    def recover_posts(self, **headers):
        self.start()
        runs.tick()
        self.respond({"code": 500})
        self.respond({"code": 502})
        self.respond({"code": 200, "results": [post()], **headers})

    def due_seconds(self):
        return float(
            self.db.execute(
                "SELECT extract(epoch from due_at-clock_timestamp()) as delay FROM private_fx_runs"
            ).fetchone()["delay"]
        )

    def test_repeated_reply_failures_back_off_and_finish_under_the_original_grant(self):
        self.recover_posts()
        for index, seconds in enumerate((300, 900), 1):
            run = self.summary()["run"]
            self.assertEqual(run["state"], "retry")
            self.assertTrue(run["partial"])
            self.assertEqual(run["recoveryRound"], index)
            self.assertAlmostEqual(self.due_seconds(), seconds, delta=3)
            self.assertIsNone(self.dashboard()["activeId"])
            runs.tick()
            self.assertEqual(self.launch.call_count, 2 * index + 2)
            self.assertNotIn("listing", self.respond({"code": 500}))
            self.assertEqual(self.respond({"code": 503})["listing"], "profile_replies")
        self.respond({"code": 200, "results": [post("13")]})
        self.assertEqual(self.summary()["run"]["state"], "done")
        self.assertFalse(self.summary()["run"]["partial"])
        self.assertEqual(self.summary()["saved"], 2)

    def test_terminal_posts_with_retry_header_keep_reply_recovery_and_obey_pause(self):
        self.recover_posts(retryAfter=1800)
        self.assertEqual(self.summary()["run"]["state"], "retry")
        self.assertTrue(self.summary()["run"]["partial"])
        self.assertAlmostEqual(self.due_seconds(), 1800, delta=3)
        self.advance()
        runs.tick()
        self.assertEqual(self.launch.call_count, 4)
        self.db.execute("UPDATE private_fx_requests SET pause_until=NULL")
        self.respond({"code": 200, "results": [post("12")]})
        self.assertEqual(self.summary()["run"]["state"], "done")

    def test_empty_reply_recovery_never_schedules_another_round(self):
        self.recover_posts()
        empty = {"code": 200, "results": [], "pageState": "end"}
        self.respond(empty)
        self.respond(empty)
        run = self.summary()["run"]
        self.assertEqual(run["state"], "done")
        self.assertTrue(run["partial"])
        self.assertIsNone(run["nextAt"])
        self.assertEqual(self.summary()["saved"], 1)
        self.advance()
        runs.tick()
        self.assertEqual(self.launch.call_count, 6)

    def test_media_after_empty_timelines_does_not_restart_a_reply_scan(self):
        self.start()
        runs.tick()
        empty = {"code": 200, "results": [], "pageState": "end"}
        self.respond({"code": 404, "reason": "route_not_found"})
        for _ in range(3):
            self.respond(empty)
        self.page("media", "content", [post("10"), post("11"), post("12")])
        for i in range(4):
            self.page("blank" + str(i), "empty")
        run = self.summary()["run"]
        self.assertEqual(run["state"], "done")
        self.assertTrue(run["partial"])
        self.assertFalse(run["rechecking"])
        self.assertIsNone(run["nextAt"])
        self.assertEqual(self.summary()["saved"], 3)
        self.advance()
        runs.tick()
        self.assertEqual(self.launch.call_count, 10)

    def test_rescan_does_not_retry_unreadable_heads_with_existing_media(self):
        self.recover_posts()
        self.db.execute("""UPDATE private_fx_runs SET requests=8,pages=4,
            empty_families='{}',fallback_listing='media',due_at=now()+interval '5 minutes'""")
        self.db.execute(
            """INSERT INTO private_fx_requests(job_id,session_tag,result,has_more,saved)
               SELECT %s,'offline',CASE WHEN i=1 THEN 'missing' ELSE 'empty' END,
                   i>=5,CASE WHEN i=1 THEN 0 ELSE 3 END
               FROM generate_series(1,8) i""", (self.jid,)
        )
        runs.tick()
        run = self.summary()["run"]
        self.assertEqual(run["state"], "done")
        self.assertTrue(run["partial"])
        self.assertIsNone(run["nextAt"])
        self.assertIn("保留", run["message"])
        self.advance()
        runs.tick()
        self.assertEqual(self.launch.call_count, 4)

    def test_old_media_only_retry_stops_before_another_request(self):
        self.recover_posts()
        self.db.execute(
            """UPDATE private_fx_runs SET requests=9,pages=5,empty_families=NULL,
               fallback_listing='media',due_at=now()+interval '1 hour'"""
        )
        self.db.execute(
            """UPDATE private_fx_progress SET parked='{"media":{"cursor":"m"},
               "articles":{"cursor":"a"}}'"""
        )
        self.db.execute(
            """INSERT INTO private_fx_requests(job_id,session_tag,result,has_more,saved)
               SELECT %s,'offline',CASE WHEN i=1 THEN 'missing' WHEN i=5 THEN 'ok'
                   ELSE 'empty' END,i>=5,CASE WHEN i>=5 THEN 3 ELSE 0 END
               FROM generate_series(1,9) i""", (self.jid,)
        )
        runs.tick()
        run = self.summary()["run"]
        self.assertEqual(run["state"], "done")
        self.assertTrue(run["partial"])
        self.assertIsNone(run["nextAt"])
        self.assertEqual(self.launch.call_count, 4)
        self.assertEqual(self.db.execute(
            "SELECT parked #>> '{media,cursor}' AS m FROM private_fx_progress"
        ).fetchone()["m"], "m")

    @contextmanager
    def busy_writer(self):
        # This test's outer transaction already owns the usual ingest lock.
        # Use a distinct key and a second backend to reproduce a real 55P03.
        with connect() as writer, patch("worker.ingest.LOCK", 735399491):
            self.db.execute("SET LOCAL lock_timeout='60ms'")
            runs.guard(writer)
            yield writer

    def test_local_lock_wait_preserves_the_authorized_page_without_charging_it(self):
        self.start_reposts()
        self.page("next", "content", [self.repost()])
        before = self.summary()["run"]
        self.advance()
        with self.busy_writer():
            runs.tick()
            run = self.summary()["run"]
            self.assertEqual(run["state"], "retry")
            self.assertIn("数据库", run["message"])
            self.assertEqual(run["requests"], before["requests"])
            self.assertEqual(run["retries"], 0)
            self.assertEqual(self.launch.call_count, 2)
            self.assertGreater(self.due_seconds(), 0)
        wire = self.respond({"code": 200, "results": [self.repost("78")]})
        self.assertEqual(wire["cursor"], "next")
        self.assertTrue(wire["includeReposts"])
        self.assertEqual(self.summary()["run"]["state"], "done")
        self.assertEqual(self.summary()["saved"], 2)

    def test_local_lock_release_while_saving_does_not_resend_the_request(self):
        self.start()
        runs.tick()
        self.advance()
        original = fx.guard
        with self.busy_writer() as writer:

            def save(db):
                try:
                    original(db)
                finally:
                    writer.rollback()

            self.launch.return_value = {"code": 200, "results": [post()]}
            with patch.object(runs, "guard"), patch.object(fx, "guard", save):
                runs.tick()
        self.assertEqual(self.launch.call_count, 2)
        self.assertEqual(self.summary()["run"]["requests"], 2)
        self.assertEqual(self.summary()["run"]["state"], "done")
        self.assertEqual(self.summary()["saved"], 1)

    def test_local_connection_failure_backoff_is_bounded_and_does_not_charge_source(self):
        self.start()
        with patch.object(runs, "guard", side_effect=psycopg.OperationalError()):
            for seconds in runs.LOCAL_DELAYS:
                runs.tick()
                self.assertEqual(self.summary()["run"]["state"], "retry")
                self.assertAlmostEqual(self.due_seconds(), seconds, delta=1)
                self.advance()
            runs.tick()
        run = self.summary()["run"]
        self.assertEqual((run["state"], run["requests"], run["retries"]), ("failed", 0, 0))
        self.assertIsNone(run["nextAt"])
        self.assertIn("数据库持续繁忙", run["message"])
        self.launch.assert_not_called()

    def test_local_wait_is_cancelable_without_sending(self):
        self.start()
        with self.busy_writer():
            runs.tick()
            self.assertEqual(self.send("stop", id=self.jid).status_code, 200)
        self.advance()
        runs.tick()
        self.launch.assert_not_called()
        self.assertEqual(self.summary()["run"]["state"], "stopped")

    def test_local_save_rechecks_authority_after_lock_wait(self):
        self.start()
        runs.tick()
        self.advance()
        self.launch.return_value = {"code": 200, "results": [post()]}

        def revoke(_delay):
            self.db.execute("UPDATE site_users SET role='user' WHERE id=%s", (self.admin_id,))

        with (
            patch.object(fx, "guard", side_effect=[psycopg.errors.LockNotAvailable(), None]),
            patch.object(fx.time, "sleep", side_effect=revoke),
        ):
            runs.tick()
        self.admin_id = site_admin(self.db, self.client)
        self.assertEqual(self.launch.call_count, 2)
        self.assertEqual(self.summary()["run"]["state"], "failed")
        self.assertEqual(self.summary()["saved"], 0)

    def test_local_validation_error_does_not_consume_the_page_retry_budget(self):
        self.start()
        # Simulate the result row produced before migration 071.
        check = runs.routing.finish_idle_partial

        def old_row(db, run):
            return check(db, {k: v for k, v in run.items() if k != "empty_families"})

        with patch.object(runs.routing, "finish_idle_partial", old_row):
            runs.tick()
        run = self.summary()["run"]
        self.assertEqual((run["state"], run["requests"], run["retries"]), ("failed", 0, 0))
        self.assertIn("未发送", run["message"])
        self.assertIsNone(run["nextAt"])
        self.advance()
        runs.tick()
        self.launch.assert_not_called()

    def test_empty_head_does_not_count_as_a_failed_request_for_the_next_round(self):
        self.start()
        runs.tick()
        for _ in range(6):
            self.respond({"code": 503})
        self.respond({"code": 200, "results": [], "pageState": "end"})
        run = self.summary()["run"]
        self.assertEqual((run["state"], run["recoveryRound"], run["retries"]), ("retry", 1, 0))

    def test_quota_resume_keeps_prior_empty_reply_evidence(self):
        self.start()
        runs.tick()
        empty = {"code": 200, "results": [], "pageState": "end"}
        self.respond(empty)
        with personal_limit(2):
            self.respond(empty)
        self.assertEqual(self.summary()["run"]["state"], "quota")
        self.advance()
        self.assertEqual(self.send("run", id=self.jid, action="timeline", confirm=True).status_code, 202)
        self.respond({"code": 200, "results": [post()]})
        run = self.summary()["run"]
        self.assertEqual(run["state"], "done")
        self.assertTrue(run["partial"])
        self.assertIsNone(run["nextAt"])

    def test_failing_lists_followed_by_empty_article_are_not_a_complete_scan(self):
        self.start()
        runs.tick()
        for _ in range(6):
            self.respond({"code": 500})
        self.respond({"code": 200, "results": [], "pageState": "end"})
        self.assertEqual(self.summary()["run"]["state"], "retry")
        self.assertTrue(self.summary()["run"]["partial"])
        self.assertNotIn("listing", self.respond({"code": 200, "results": [post()]}))
        self.assertEqual(self.summary()["run"]["state"], "done")

    def test_recovery_quota_or_stop_never_restarts_and_legacy_done_requires_confirmation(self):
        self.recover_posts()
        with personal_limit(4):
            self.respond({"code": 503})
        self.assertEqual(self.summary()["run"]["state"], "quota")
        self.advance()
        runs.tick()
        self.assertEqual(self.launch.call_count, 5)
        self.assertEqual(
            self.send("run", id=self.jid, action="timeline", confirm=True).status_code, 202
        )
        self.assertEqual(self.respond({"code": 503})["listing"], "profile_replies")
        self.assertEqual(self.summary()["run"]["state"], "retry")
        self.assertEqual(self.send("stop", id=self.jid).status_code, 200)
        self.advance()
        runs.tick()
        self.assertEqual(self.launch.call_count, 6)
        self.db.execute("UPDATE private_fx_runs SET state='done', listing='statuses'")
        self.assertTrue(self.summary()["run"]["partial"])
        runs.tick()
        self.assertEqual(self.launch.call_count, 6)

    def test_recovery_cannot_continue_under_a_new_session_or_revoked_access(self):
        self.recover_posts()
        self.tag.return_value = "changed"
        self.advance()
        runs.tick()
        self.assertEqual(self.summary()["run"]["state"], "failed")
        self.assertEqual(self.launch.call_count, 4)

    def test_recovery_respects_permission_denial(self):
        self.recover_posts()
        self.respond({"code": 403, "reason": "protected"})
        self.assertEqual(self.summary()["run"]["state"], "failed")
        self.assertTrue(self.summary()["run"]["partial"])
        self.advance()
        runs.tick()
        self.assertEqual(self.launch.call_count, 5)

    def test_placeholder_then_empty_end_cannot_close_missing_reply_scan(self):
        self.recover_posts()
        self.assertEqual(self.page("opaque", "empty")["state"], "queued")
        end = self.page(None, "end")
        self.assertEqual(end["state"], "waiting")
        self.assertTrue(end["partial"])
        self.assertEqual(end["listing"], "profile_replies")
        self.assertEqual(self.page("next", "content", [post("14")])["state"], "queued")
        self.assertEqual(self.page(None, "end")["state"], "done")

    def test_unparsed_page_is_recovered_from_input_cursor_not_skipped(self):
        self.start()
        runs.tick()
        self.page("p2", "content", [post()])
        self.respond(
            {
                "code": 200,
                "results": [],
                "pageState": "filtered",
                "filterKind": "unparsed",
                "cursor": {"bottom": "p3"},
            }
        )
        self.assertEqual(self.respond({"code": 503})["listing"], "profile_replies")
        self.assertEqual(
            self.respond({"code": 200, "results": [post("12")]})["listing"], "statuses"
        )
        resume = self.respond({"code": 200, "results": [post("13")], "cursor": {"bottom": "p3"}})
        self.assertEqual(resume["cursor"], "p2")
        self.assertEqual(self.summary()["run"]["state"], "queued")
        self.assertEqual(self.respond({"code": 200, "results": []})["cursor"], "p3")
        self.assertEqual(self.summary()["run"]["state"], "done")
        self.assertEqual(self.summary()["saved"], 3)

    def test_switch_cannot_outlive_quota_or_user_stop(self):
        self.start()
        runs.tick()
        with personal_limit(1):
            self.respond({"code": 503})
        self.assertEqual(self.summary()["run"]["state"], "quota")
        self.advance()
        runs.tick()
        self.assertEqual(self.launch.call_count, 2)
        self.assertEqual(
            self.send("run", id=self.jid, action="timeline", confirm=True).status_code, 202
        )

        def cancel(_):
            self.send("stop", id=self.jid)
            return {"code": 503}

        self.launch.side_effect = cancel
        runs.tick()
        self.assertEqual(self.launch.call_args.args[0]["listing"], "profile_replies")
        self.assertEqual(self.summary()["run"]["state"], "stopped")
        self.assertEqual(
            self.db.execute("SELECT listing FROM private_fx_progress").fetchone()["listing"],
            "profile_replies",
        )

    def test_retry_after_and_denial_never_switch_authenticated_routes(self):
        self.start()
        runs.tick()
        self.respond({"code": 503, "retryAfter": 900})
        self.assertEqual(self.summary()["run"]["state"], "retry")
        seconds = self.db.execute(
            "SELECT extract(epoch from due_at-clock_timestamp()) as left FROM private_fx_runs"
        ).fetchone()["left"]
        self.assertAlmostEqual(float(seconds), 900, delta=2)
        self.assertEqual(self.summary()["run"]["listing"], "replies")
        self.advance()
        runs.tick()
        self.assertEqual(self.launch.call_count, 2)
        self.db.execute("UPDATE private_fx_requests SET pause_until=NULL")
        self.respond({"code": 403, "reason": "protected"})
        self.assertEqual(self.summary()["run"]["state"], "failed")
        self.assertEqual(self.summary()["run"]["listing"], "replies")

    def test_legacy_status_cursor_is_parked_on_fresh_grant_then_restored(self):
        self.start()
        runs.tick()
        self.respond({"code": 200, "results": [post()], "cursor": {"bottom": "status-next"}})
        self.db.execute("UPDATE private_fx_progress SET listing='statuses'")
        self.db.execute("UPDATE private_fx_runs SET listing='statuses',state='done'")
        self.assertEqual(
            self.send("run", id=self.jid, action="next", confirm=True).status_code, 202
        )
        missing = {"code": 404, "reason": "route_not_found"}
        self.assertNotIn("cursor", self.respond(missing))
        self.assertNotIn("cursor", self.respond(missing))
        wire = self.respond({"code": 200, "results": [post("12")]})
        self.assertEqual(wire["listing"], "statuses")
        self.assertEqual(wire["cursor"], "status-next")
        self.assertEqual(self.summary()["saved"], 2)

    def test_quota_stop_requires_explicit_resume_after_recovery(self):
        self.start()
        runs.tick()
        self.advance()
        self.db.execute(
            """insert into private_fx_requests(job_id,session_tag,result,started_at)
            select %s,'other','ok',clock_timestamp()-interval '10 seconds' from generate_series(1,25)""",
            (self.jid,),
        )
        runs.tick()
        self.assertEqual(self.summary()["run"]["state"], "quota")
        self.assertIsNotNone(self.summary()["run"]["nextAt"])
        self.assertIsNone(self.dashboard()["activeId"])
        self.assertEqual(
            self.send("run", id=self.jid, action="timeline", confirm=True).status_code, 429
        )
        self.launch.assert_called_once()
        self.advance()
        self.launch.return_value = {"code": 200, "results": [post()]}
        runs.tick()
        self.launch.assert_called_once()
        self.assertEqual(
            self.send("run", id=self.jid, action="timeline", confirm=True).status_code, 202
        )
        runs.tick()
        self.assertEqual(self.summary()["run"]["state"], "done")
        self.assertEqual(self.launch.call_args.args[0]["target"], "id:42")

    def test_single_post_grant_never_becomes_a_timeline(self):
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

    def test_single_post_handoffs_keep_the_granted_id(self):
        self.jid = str(
            self.db.execute("""insert into jobs(job_type,dedupe_key,payload,state,last_error_code)
            values ('status','special','{"id":"11","source":"fxembed"}','paused','post_protected')
            returning job_id""").fetchone()["job_id"]
        )
        self.assertEqual(
            self.send("run", id=self.jid, action="status", confirm=True).status_code, 202
        )
        for route in (None, "by_id", "by_rest_ids", "by_ids"):
            wire = self.respond(
                {"code": 503} if route != "by_ids" else {"code": 200, "status": post()}
            )
            self.assertEqual(wire.get("listing"), route)
            self.assertEqual((wire["kind"], wire["target"]), ("status", "11"))
        self.assertEqual(self.summary()["run"]["state"], "done")
        self.assertEqual(self.summary()["saved"], 1)
        self.assertEqual(self.dashboard()["used"], 4)

    def test_lost_eligibility_while_waiting_releases_the_active_slot(self):
        self.start()
        self.db.execute("update private_fx_runs set due_at=clock_timestamp()+interval '2 hours'")
        self.db.execute("update targets set state='disabled' where handle='example'")
        runs.tick()
        self.launch.assert_not_called()
        self.assertIsNone(self.dashboard()["activeId"])

    def test_expired_private_cursor_recovers_once_without_replaying_forever(self):
        self.start()
        runs.tick()
        self.page("stale", "content", [post()])
        self.assertEqual(self.respond({"code": 404})["cursor"], "stale")
        self.assertEqual(self.respond({"code": 404})["cursor"], "stale")
        runs.tick()
        self.assertEqual(self.launch.call_count, 4)
        self.assertIn("首页", self.summary()["run"]["message"])
        first = self.respond({"code": 200, "results": [post()], "cursor": {"bottom": "fresh"}})
        self.assertEqual(first, {"kind": "timeline", "target": "id:42"})
        self.assertEqual(self.summary()["saved"], 1)
        for _ in range(2):
            self.assertEqual(self.respond({"code": 404})["cursor"], "fresh")
        self.advance()
        runs.tick()
        self.assertEqual(self.launch.call_count, 7)
        self.assertEqual(self.summary()["run"]["state"], "failed")
        self.assertIsNone(self.summary()["run"]["nextAt"])
        self.assertEqual(self.summary()["saved"], 1)

    def test_recovered_head_has_its_own_failure_count(self):
        self.start()
        runs.tick()
        self.page("old", "content", [post()])
        self.respond({"code": 404})
        self.respond({"code": 404})
        self.assertNotIn("cursor", self.respond({"code": 404}))
        self.assertEqual(self.summary()["run"]["retries"], 1)
        self.assertLessEqual(self.due_seconds(), 60)

    def test_missing_page_with_explicit_rate_limit_preserves_cursor(self):
        self.start()
        runs.tick()
        self.page("old", "content", [post()])
        self.respond({"code": 404})
        self.respond({"code": 404, "reason": "rate_limited"})
        runs.tick()
        self.assertGreater(self.due_seconds(), 86300)
        self.assertEqual(self.summary()["action"], "next")
        self.assertIn("限流", self.summary()["run"]["message"])
        self.assertEqual(self.launch.call_count, 4)

    def test_old_missing_retry_heals_only_the_failed_listing_and_obeys_the_deadline(self):
        self.start()
        runs.tick()
        self.page("expired", "content", [post()])
        self.db.execute(
            """UPDATE private_fx_progress SET parked='{"statuses":{"cursor":"other"}}'"""
        )
        self.db.execute("""UPDATE private_fx_runs SET requests=3,retries=3,state='retry',
            due_at=clock_timestamp()+interval '15 minutes'""")
        self.db.execute(
            """INSERT INTO private_fx_requests(job_id,session_tag,result,finished_at)
            SELECT %s,'offline','missing',clock_timestamp() FROM generate_series(1,3)""",
            (self.jid,),
        )
        runs.tick()
        self.assertEqual(self.launch.call_count, 2)
        self.assertGreater(self.due_seconds(), 880)
        self.assertIn("首页", self.summary()["run"]["message"])
        self.assertNotIn("cursor", self.respond({"code": 404, "reason": "route_not_found"}))
        wire = self.respond({"code": 200, "results": [post("99")]})
        self.assertNotIn("cursor", wire)
        self.assertEqual(wire["listing"], "profile_replies")
        self.assertEqual(self.summary()["saved"], 2)
        self.assertEqual(self.summary()["run"]["state"], "done")
        self.assertEqual(
            self.db.execute(
                "SELECT parked #>> '{statuses,cursor}' AS c FROM private_fx_progress"
            ).fetchone()["c"],
            "other",
        )

    def test_first_repost_page_after_route_change_respects_author_identity(self):
        self.start_reposts()
        self.respond({"code": 404, "reason": "route_not_found"})
        wire = self.respond({"code": 200, "results": [self.repost()]})
        self.assertEqual(wire["listing"], "profile_replies")
        self.assertTrue(wire["includeReposts"])
        self.assertEqual(self.summary()["run"]["state"], "done")
        self.assertEqual(self.summary()["saved"], 1)

    def test_foreign_repost_identity_fails_closed_with_a_specific_reason(self):
        self.start_reposts()
        foreign = self.repost()
        foreign["author"]["id"] = "11"
        self.respond({"code": 200, "results": [foreign]})
        self.assertEqual(self.summary()["run"]["state"], "failed")
        self.assertIn("转推者", self.summary()["run"]["message"])
        self.assertIsNone(self.summary()["run"]["nextAt"])
        self.assertEqual(self.summary()["saved"], 0)

    def test_route_404_without_evidence_retries_same_route_after_backoff(self):
        self.start()
        runs.tick()
        self.advance()
        self.launch.return_value = {"code": 404}
        runs.tick()
        runs.tick()
        self.assertEqual(self.launch.call_count, 2)
        self.assertEqual(self.summary()["run"]["state"], "retry")
        self.advance()
        runs.tick()
        self.assertEqual(self.launch.call_args.args[0], {"kind": "timeline", "target": "id:42"})
        self.assertEqual(self.summary()["run"]["retries"], 2)

    def test_private_page_stops_after_five_failures_and_manual_restart_keeps_cursor(self):
        self.start()
        runs.tick()
        self.respond({"code": 200, "results": [post()], "cursor": {"bottom": "p2"}})
        for _ in range(5):
            self.respond({"code": 502, "reason": "transport"})
        run = self.summary()["run"]
        self.assertEqual((run["state"], run["retries"], run["nextAt"]), ("failed", 5, None))
        self.assertTrue(run["partial"])
        self.assertIn("停止", run["message"])
        self.advance()
        runs.tick()
        self.assertEqual(self.launch.call_count, 7)
        self.assertEqual(self.summary()["saved"], 1)
        self.assertEqual(self.send("run", id=self.jid, action="next", confirm=True).status_code, 202)
        self.assertEqual(self.respond({"code": 200, "results": [post("12")]})["cursor"], "p2")
        self.assertEqual(self.summary()["run"]["state"], "done")

    def test_successful_pages_with_provider_wait_do_not_consume_failure_budget(self):
        self.start()
        runs.tick()
        for index in range(6):
            self.respond({"code": 200, "results": [post(str(20 + index))],
                          "cursor": {"bottom": f"p{index}"}, "retryAfter": 360})
            self.db.execute("UPDATE private_fx_requests SET pause_until=NULL")
        self.respond({"code": 200, "results": [post("26")]})
        self.assertEqual(self.summary()["saved"], 7)
        self.assertEqual(self.summary()["run"]["state"], "done")

    def test_delayed_recovery_from_legacy_run_cannot_start_a_fourth_round(self):
        self.recover_posts()
        self.db.execute("UPDATE private_fx_runs SET recovery_round=4")
        runs.tick()
        run = self.summary()["run"]
        self.assertEqual((run["state"], run["nextAt"]), ("failed", None))
        self.assertEqual(self.summary()["saved"], 1)
        self.assertEqual(self.launch.call_count, 4)

    def test_old_over_budget_run_stops_even_before_delayed_retry_is_due(self):
        self.start()
        self.db.execute("""UPDATE private_fx_runs SET state='retry',retries=6,requests=6,
                           due_at=now()+interval '6 hours'""")
        runs.tick()
        run = self.summary()["run"]
        self.assertEqual((run["state"], run["nextAt"]), ("failed", None))
        self.assertEqual(run["requests"], 6)
        self.advance()
        runs.tick()
        self.launch.assert_not_called()

    def test_denial_stops_even_if_wrapped_in_a_retryable_response(self):
        self.start()
        runs.tick()
        self.respond({"code": 404, "reason": "protected"})
        self.assertEqual(self.summary()["run"]["state"], "failed")
        self.advance()
        runs.tick()
        self.assertEqual(self.launch.call_count, 2)

    def test_failing_reply_lists_do_not_restart_after_three_recovery_rounds(self):
        self.recover_posts()
        for _ in range(3):
            self.respond({"code": 500})
            self.respond({"code": 503})
        run = self.summary()["run"]
        self.assertEqual((run["state"], run["nextAt"]), ("failed", None))
        self.assertTrue(run["partial"])
        self.assertEqual(self.summary()["saved"], 1)
        self.advance()
        runs.tick()
        self.assertEqual(self.launch.call_count, 10)

    def test_retry_preserves_author_and_cursor_past_login_expiry(self):
        self.start()
        runs.tick()
        self.advance()
        self.launch.return_value = {"code": 200, "results": [post()], "cursor": {"bottom": "p2"}}
        runs.tick()
        self.db.execute("UPDATE site_sessions SET expires_at=now()-interval '1 minute'")
        self.admin_id = site_admin(self.db, self.client)
        self.launch.side_effect = TimeoutError
        for attempt in range(1, 5):
            self.advance()
            runs.tick()
            runs.tick()
            r = self.summary()["run"]
            self.assertEqual((r["state"], r["retries"]), ("retry", attempt))
            self.assertIsNone(self.dashboard()["activeId"])
            self.assertEqual(self.launch.call_count, attempt + 2)
            self.assertEqual(self.launch.call_args.args[0]["cursor"], "p2")
            delay = self.db.execute(
                "select extract(epoch from due_at-now()) d from private_fx_runs"
            ).fetchone()["d"]
            self.assertGreaterEqual(delay, [60, 300, 900, 3600, 21600][min(attempt - 1, 4)])
        self.advance()
        self.launch.side_effect = None
        self.launch.return_value = {"code": 200, "results": [post("12")]}
        runs.tick()
        self.assertEqual(self.summary()["run"]["state"], "done")
        self.assertEqual(self.summary()["run"]["retries"], 0)
        self.assertEqual(self.summary()["saved"], 2)

    def test_retry_releases_slot_and_explicit_stops_cancel_pending_work(self):
        self.start()
        self.launch.return_value = {"code": 500}
        runs.tick()
        self.assertEqual(
            self.send("run", id=self.jid, action="profile", confirm=True).status_code, 409
        )
        self.assertEqual(
            self.send("run", id=self.ids[1], action="profile", confirm=True).status_code, 202
        )
        self.advance()
        runs.tick()
        self.assertEqual(self.launch.call_args.args[0]["target"], "second")
        self.assertEqual(self.send("stop", id=self.jid).status_code, 200)
        self.assertEqual(self.send("stop", id=self.ids[1]).status_code, 200)
        self.advance()
        runs.tick()
        self.assertEqual(self.launch.call_count, 2)
        self.assertEqual(
            [r["run"]["state"] for r in self.dashboard()["targets"]], ["stopped", "stopped"]
        )

    def test_interrupted_request_is_not_lost_or_replayed_immediately(self):
        self.start()
        self.db.execute("update private_fx_runs set state='running'")
        runs.tick()
        self.assertEqual(self.summary()["run"]["state"], "retry")
        self.launch.assert_not_called()
        self.advance()
        runs.tick()
        self.launch.assert_called_once()

    def test_denial_does_not_retry(self):
        self.start()
        self.launch.return_value = {"code": 403, "reason": "protected"}
        runs.tick()
        self.advance()
        runs.tick()
        self.assertEqual(self.summary()["run"]["state"], "failed")
        self.launch.assert_called_once()

    def test_repeated_pages_defer_and_keep_the_latest_valid_cursor(self):
        self.start()
        runs.tick()
        for token in ("p2", "p3", "p4"):
            self.advance()
            self.launch.return_value = {
                "code": 200,
                "results": [post()],
                "cursor": {"bottom": token},
            }
            runs.tick()
        self.assertEqual(self.summary()["run"]["state"], "retry")
        self.advance()
        self.launch.return_value = {"code": 200, "results": [post("12")]}
        runs.tick()
        self.assertEqual(self.launch.call_args.args[0]["cursor"], "p4")
        self.assertEqual(self.summary()["run"]["state"], "done")

    def page(self, token, page_state, posts=None):
        self.advance()
        self.launch.return_value = {
            "code": 200,
            "results": posts or [],
            "pageState": page_state,
            "cursor": {"bottom": token},
        }
        runs.tick()
        return self.summary()["run"]

    def test_repeated_pinned_post_is_archived_once_and_not_a_page_signature(self):
        self.start()
        runs.tick()
        pinned = post("71")
        pinned["author"]["pinned_tweet_ids_str"] = ["71"]
        with patch.object(fx, "ingest_page", wraps=fx.ingest_page) as persist:
            for token in ("p1", "p2"):
                self.advance()
                self.launch.return_value = {
                    "code": 200,
                    "pinned": pinned,
                    "results": [],
                    "pageState": "empty",
                    "cursor": {"bottom": token},
                }
                runs.tick()
            persist.assert_called_once()
        self.assertEqual(self.summary()["saved"], 1)
        self.assertEqual(self.summary()["run"]["state"], "done")
        self.assertEqual(self.summary()["run"]["retries"], 0)
        self.assertEqual(
            self.db.execute("select post_id from profile_pins where user_id='42'").fetchone()[
                "post_id"
            ],
            "71",
        )
        self.assertEqual(self.summary()["action"], "next")

    def test_separate_pin_does_not_replace_any_of_the_twenty_regular_posts(self):
        self.start()
        runs.tick()
        self.advance()
        pinned = post("71")
        pinned["author"]["pinned_tweet_ids_str"] = ["71"]
        rows = [post(str(i)) for i in range(10, 30)]
        rows[0]["author"]["pinned_tweet_ids_str"] = []
        self.launch.return_value = {
            "code": 200,
            "pageState": "content",
            "pinned": pinned,
            "results": rows,
        }
        runs.tick()
        self.assertEqual(self.summary()["saved"], 21)
        self.assertEqual(
            self.db.execute("select post_id from profile_pins where user_id='42'").fetchone()[
                "post_id"
            ],
            "71",
        )

    def test_pin_cannot_add_an_unrelated_author(self):
        self.start()
        runs.tick()
        self.advance()
        pin = post("71", "99")
        pin["author"]["pinned_tweet_ids_str"] = ["71"]
        self.launch.return_value = {"code": 200, "pageState": "empty", "pinned": pin, "results": []}
        runs.tick()
        self.assertIsNone(self.db.execute("select 1 from posts where post_id='71'").fetchone())
        self.assertIsNone(self.db.execute("select 1 from profile_pins").fetchone())

    def test_empty_pages_after_filtering_are_not_repeated_posts(self):
        self.start()
        runs.tick()
        for i in range(4):
            self.assertEqual(self.page(str(i), "filtered")["state"], "queued")
        self.assertEqual(self.page(None, "content", [post()])["state"], "done")
        self.assertEqual(self.launch.call_args.args[0]["cursor"], "3")
        self.assertEqual(self.summary()["saved"], 1)

    def test_reposts_or_excluded_rows_are_real_pages_and_do_not_spend_retries(self):
        self.start()
        runs.tick()
        for kind in ("reposts", "excluded"):
            for i in range(7):
                self.advance()
                self.launch.return_value = {
                    "code": 200,
                    "results": [],
                    "pageState": "filtered",
                    "filterKind": kind,
                    "cursor": {"bottom": kind + str(i)},
                }
                runs.tick()
                self.assertEqual(self.summary()["run"]["state"], "queued")
        self.assertEqual(self.page(None, "content", [post()])["state"], "done")
        self.assertEqual(self.summary()["saved"], 1)

    def test_notice_only_pages_preserve_next_cursor_and_end_without_retrying(self):
        self.start()
        runs.tick()
        for i in range(2):
            self.advance()
            self.launch.return_value = {
                "code": 200,
                "results": [],
                "pageState": "filtered",
                "filterKind": "no_posts",
                "cursor": {"bottom": "notice" + str(i)},
            }
            runs.tick()
        self.assertEqual(self.summary()["run"]["state"], "done")
        self.assertEqual(self.summary()["action"], "next")

    def test_trailing_cursor_only_pages_end_scan_without_losing_resume_position(self):
        self.start()
        runs.tick()
        self.page("p1", "content", [post()])
        self.assertEqual(self.page("p2", "empty")["state"], "queued")
        result = self.page("p3", "empty")
        self.assertEqual(result["state"], "done")
        self.assertIn("空页", result["message"])
        self.assertEqual(self.summary()["action"], "next")
        self.advance()
        runs.tick()
        self.assertEqual(self.launch.call_count, 4)
        self.assertEqual(self.summary()["saved"], 1)

    def test_empty_then_content_resets_streak_and_explicit_end_discards_phantom_cursor(self):
        self.start()
        runs.tick()
        self.page("p1", "empty")
        self.page("p2", "content", [post()])
        self.assertEqual(self.page("p3", "empty")["state"], "queued")
        self.assertEqual(self.page("p4", "end")["state"], "done")
        self.assertEqual(self.summary()["action"], "timeline")
        self.assertEqual(self.summary()["saved"], 1)

    def test_spending_last_request_stops_with_next_cursor_intact(self):
        self.start()
        runs.tick()
        self.advance()
        self.launch.return_value = {"code": 200, "results": [post()], "cursor": {"bottom": "p2"}}
        with personal_limit(1):
            runs.tick()
            self.assertEqual(self.summary()["run"]["state"], "quota")
            self.assertEqual(self.summary()["action"], "next")
            self.assertEqual(self.summary()["saved"], 1)
        self.advance()
        runs.tick()
        self.assertEqual(self.launch.call_count, 2)

    def test_inflight_reservation_and_late_failure_cannot_restart_stopped_account(self):
        self.start()

        def late_failure(_payload):
            self.assertEqual(self.send("stop", id=self.jid).status_code, 200)
            return {"code": 503}

        self.launch.side_effect = late_failure
        runs.tick()
        self.advance()
        runs.tick()
        self.assertEqual(self.summary()["run"]["state"], "stopped")
        self.launch.assert_called_once()

    def test_quota_exhaustion_also_stops_deferred_retry_before_window_resets(self):
        self.start()
        self.launch.return_value = {"code": 503}
        runs.tick()
        other = self.ids[1]
        self.assertEqual(
            self.send("run", id=other, action="profile", confirm=True).status_code, 202
        )
        self.advance()
        self.launch.return_value = {
            "code": 200,
            "user": {"id": "43", "screen_name": "second", "protected": True},
        }
        runs.tick()
        self.advance()
        self.launch.return_value = {"code": 200, "results": []}
        with personal_limit(1):
            runs.tick()
        self.assertEqual(self.summary()["run"]["state"], "quota")
        self.advance()
        runs.tick()
        self.assertEqual(self.launch.call_count, 3)

    def test_pending_request_is_not_marked_interrupted_by_another_worker(self):
        self.start()
        self.db.execute("update private_fx_runs set state='running'")
        self.db.execute(
            "insert into private_fx_requests(job_id,session_tag) values (%s,'offline')", (self.jid,)
        )
        self.assertGreater(runs.tick(), 1)
        self.assertEqual(self.summary()["run"]["state"], "running")
        self.launch.assert_not_called()

    def test_duplicate_cursor_and_failed_save_keep_the_same_grant(self):
        self.start()
        runs.tick()
        for _ in range(2):
            self.advance()
            self.launch.return_value = {
                "code": 200,
                "results": [post()],
                "cursor": {"bottom": "p2"},
            }
            runs.tick()
        self.assertEqual(self.summary()["run"]["state"], "retry")
        self.assertEqual(self.summary()["action"], "next")
        self.advance()
        with patch.object(fx, "_archive", side_effect=OSError):
            runs.tick()
        self.assertEqual(self.summary()["run"]["retries"], 2)
        self.advance()
        self.launch.return_value = {"code": 200, "results": [post("12")]}
        runs.tick()
        self.assertEqual(self.launch.call_args.args[0]["cursor"], "p2")
        self.assertEqual(self.summary()["run"]["state"], "done")

    def test_quota_beats_provider_delay_and_stops_first_free_binding(self):
        self.start()
        self.db.execute(
            """insert into private_fx_requests(job_id,session_tag,result,started_at)
            values (%s,'other','ok',clock_timestamp()-interval '10 seconds')""",
            (self.jid,),
        )
        with personal_limit(1):
            self.launch.return_value["retryAfter"] = 90000
            runs.tick()
            self.assertEqual(self.summary()["run"]["state"], "quota")
            self.assertEqual(self.summary()["authorId"], "42")
            self.assertEqual(self.dashboard()["used"], 1)
        self.launch.assert_called_once()

    def test_demotion_invalidates_pending_grant_without_sending(self):
        self.start()
        self.db.execute("UPDATE site_users SET role='user' WHERE id=%s", (self.admin_id,))
        runs.tick()
        self.launch.assert_not_called()
        self.admin_id = site_admin(self.db, self.client)
        self.assertEqual(self.summary()["run"]["state"], "failed")
        self.assertIn("管理员", self.summary()["run"]["message"])

    def test_demotion_during_request_rolls_back_the_response(self):
        self.start()

        def demote(payload):
            self.db.execute("UPDATE site_users SET role='user' WHERE id=%s", (self.admin_id,))
            return {"code": 200, "user": {"id": "42", "screen_name": "example"}}

        self.launch.side_effect = demote
        runs.tick()
        self.admin_id = site_admin(self.db, self.client)
        self.assertIsNone(self.summary()["authorId"])
        self.assertEqual(self.summary()["run"]["state"], "failed")
        self.launch.assert_called_once()

    def test_pre_migration_grants_keep_their_original_target(self):
        self.start()
        self.db.execute(
            "UPDATE private_fx_runs SET authorized_by=NULL,owner_hash='legacy',code_tag='legacy'"
        )
        runs.tick()
        self.launch.assert_called_once_with({"kind": "profile", "target": "example"})
        self.assertEqual(self.summary()["authorId"], "42")
