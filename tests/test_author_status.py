import os
from contextlib import nullcontext
from unittest import TestCase
from unittest.mock import patch

from worker import api, ingest
from worker.database import connect


class AuthorStatusTest(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.enterContext(patch("worker.api.connect", return_value=nullcontext(self.db)))
        self.enterContext(patch.dict(os.environ, ARCHIVE_REQUIRE_LOGIN="1", ARCHIVE_PASSWORD=""))
        self.viewer = self.enterContext(patch("worker.site_auth.current_user"))
        self.viewer.return_value = {"id": 1, "role": "admin"}
        self.client = api.app.test_client()
        self.db.execute("INSERT INTO targets(handle,source) VALUES ('writer','fxembed')")
        ingest.save_public_profile(
            self.db, "writer", {"id": "42", "screen_name": "Writer", "protected": False}
        )

    def park(self):
        self.db.execute("UPDATE targets SET state='paused' WHERE handle='writer'")
        ingest.queue(
            self.db,
            "timeline",
            "review",
            {
                "handle": "writer",
                "userId": "42",
                "source": "fxembed",
                "reviewParked": True,
            },
        )
        self.db.execute("""UPDATE jobs SET state='paused',last_error_code='profile_suspected'
                           WHERE dedupe_key='review'""")

    def assert_status(self, status):
        listing = self.client.get("/api/accounts?limit=20").json["accounts"]
        detail = self.client.get("/api/accounts/42").json["account"]
        for row in [next(a for a in listing if a["id"] == "42"), detail]:
            self.assertEqual(row["accountStatus"], status)
            self.assertFalse({"job_id", "payload", "last_error_code", "_suspected"} & row.keys())

    def test_only_current_parked_foreground_owner_can_be_suspected(self):
        self.park()
        ingest.queue(
            self.db,
            "timeline",
            "sweep",
            {
                "source": "fxembed",
                "handle": "writer",
                "userId": "42",
                "backlog": True,
            },
        )
        self.assert_status("suspected")
        self.db.execute("UPDATE targets SET state='waiting'")
        self.assert_status("public")
        self.db.execute("UPDATE targets SET state='paused'")
        self.db.execute("""UPDATE jobs SET payload=payload-'reviewParked' WHERE dedupe_key='review'""")
        self.assert_status("public")
        self.db.execute("""UPDATE jobs SET payload=payload||'{"reviewParked":true,"userId":"84"}'
                           WHERE dedupe_key='review'""")
        self.assert_status("public")
        self.db.execute("""UPDATE jobs SET payload=payload||'{"userId":"42"}' WHERE dedupe_key='review'""")
        ingest.queue(self.db, "timeline", "new", {"source": "fxembed", "handle": "writer", "userId": "42"})
        self.assert_status("public")

    def test_confirmed_suspension_is_scoped_to_id_and_resolves(self):
        self.park()
        self.db.execute("""INSERT INTO remote_accounts(handle,user_id,reason)
                           VALUES ('writer','84','suspended')""")
        self.assert_status("suspected")
        self.db.execute("UPDATE remote_accounts SET user_id='42'")
        self.assert_status("suspended")
        self.db.execute("UPDATE remote_accounts SET resolved_at=now()")
        self.db.execute("UPDATE targets SET state='waiting'")
        self.assert_status("public")
        self.db.execute("INSERT INTO targets(handle,source) VALUES ('unknown','fxembed')")
        rows = self.client.get("/api/accounts").json["accounts"]
        self.assertEqual(next(a for a in rows if a["handle"] == "unknown")["accountStatus"], "unknown")

    def test_member_only_sees_status_for_granted_authors(self):
        self.park()
        self.db.execute("INSERT INTO protected_authors(user_id,handle) VALUES ('42','writer')")
        self.assert_status("protected")
        uid = self.db.execute("""INSERT INTO site_users(username,password_hash)
                                 VALUES ('viewer','unused') RETURNING id""").fetchone()["id"]
        self.viewer.return_value = {"id": uid, "role": "user"}
        self.db.execute(
            "INSERT INTO site_links(owner_id,kind,target,x_uid) VALUES (%s,'handle','writer','42')", (uid,)
        )
        self.assertEqual(self.client.get("/api/accounts").json["accounts"], [])
        self.assertEqual(self.client.get("/api/accounts/writer").status_code, 404)
        self.db.execute("UPDATE site_users SET can_view_protected=true WHERE id=%s", (uid,))
        self.assert_status("protected")
        self.db.execute("DELETE FROM protected_authors WHERE user_id='42'")
        self.assert_status("suspected")
        self.db.execute("DELETE FROM site_links WHERE owner_id=%s", (uid,))
        self.assertEqual(self.client.get("/api/accounts").json["accounts"], [])
        self.assertEqual(self.client.get("/api/accounts/42").status_code, 404)
