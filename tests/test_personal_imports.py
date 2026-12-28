from contextlib import nullcontext
from unittest import TestCase
from unittest.mock import patch

from flask import Flask, g

from worker import personal_imports as personal
from worker.database import connect

BASE = "/api/personal"
PROFILE = {"uid": "123", "handle": "sample", "name": "样例"}
POST = {"id": "987", "kind": "post", "text": "我的归档", "createdAt": "2020-02-02T03:00:00+03:00"}


class PersonalImportTests(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.enterContext(patch.object(personal, "connect", return_value=nullcontext(self.db)))
        self.member, self.admin = self.db.execute(
            """INSERT INTO site_users(username,password_hash,role)
               VALUES ('import_test','-', 'user'),('import_admin','-', 'admin') RETURNING id,role"""
        ).fetchall()
        self.user = self.member
        app = Flask(__name__)
        app.testing = True
        app.register_blueprint(personal.imports)

        @app.before_request
        def authenticate():
            g.site_user = self.user

        self.client = app.test_client()

    def upload(self, entries, **options):
        return self.client.post(BASE + "/import", json={**PROFILE, "entries": entries, **options})

    def library(self, **args):
        result = self.client.get(BASE + "/library", query_string=args)
        self.assertEqual(result.status_code, 200, result.data)
        return result.json

    def test_separate_accounts_owners_and_kinds_even_for_admin(self):
        empty = {"accounts": [], "entries": [], "total": 0, "pageSize": 30}
        self.assertEqual(self.library(), empty)
        before = self.db.execute("SELECT count(*) AS n FROM posts").fetchone()
        self.assertEqual(self.upload([]).json, {"added": 0, "updated": 0})
        entries = [dict(POST, kind=k) for k in ("post", "like", "bookmark")]
        self.assertEqual(self.upload(entries + entries).json, {"added": 3, "updated": 0})
        self.assertEqual(self.upload(entries).json, {"added": 0, "updated": 0})
        self.assertEqual(
            self.upload([dict(POST, text="更新")], handle="renamed").json, {"added": 0, "updated": 1}
        )
        self.assertEqual(self.upload([POST], uid="555").json["added"], 1)
        page = self.library(uid="")
        self.assertEqual(page["accounts"], [dict(PROFILE, handle="renamed"), dict(PROFILE, uid="555")])
        self.assertEqual(
            page["entries"], [dict(POST, text="更新", createdAt="2020-02-02T00:00:00Z", media=[])]
        )
        self.assertEqual(self.library(uid="555")["entries"][0]["text"], POST["text"])
        for kind in ("like", "bookmark"):
            self.assertEqual(self.library(kind=kind)["entries"][0]["text"], POST["text"])
        self.user = self.admin
        self.assertEqual(self.library(uid="123"), empty)
        self.assertEqual(self.upload([dict(POST, text="admin")]).json["added"], 1)
        self.assertEqual(self.library()["entries"][0]["text"], "admin")
        self.user = self.member
        self.assertEqual(self.library()["entries"][0]["text"], "更新")
        self.assertEqual(self.db.execute("SELECT count(*) AS n FROM posts").fetchone(), before)

    def test_pagination_literal_search_and_no_auth(self):
        self.user = None
        self.assertEqual(self.client.get(BASE + "/library").status_code, 401)
        self.assertEqual(self.upload([POST]).status_code, 401)
        self.user = self.member
        entries = [dict(POST, id=str(i), createdAt=None) for i in range(1, 201)]
        entries[-1]["text"] = "100%_ABC"
        self.assertEqual(self.upload(entries).json["added"], 200)
        first = self.library()
        self.assertEqual((first["pageSize"], first["total"], len(first["entries"])), (30, 200, 30))
        self.assertEqual(first["entries"][0]["id"], "200")
        self.assertEqual(self.library(page=2)["entries"][0]["id"], "170")
        self.assertEqual(self.library(q="%_abc")["total"], 1)
        self.assertEqual(self.library(uid="999")["total"], 0)

    def test_invalid_batches_are_atomic(self):
        for bad in ({"uid": "01"}, {"uid": "../"}, {"handle": "@bad"}, {"name": ""}, {"owner_id": 123}):
            self.assertEqual(self.upload([], **bad).status_code, 400)
        for bad in (
            {"kind": "other"},
            {"kind": []},
            {"id": 4},
            {"id": "0"},
            {"id": "1/2"},
            {"createdAt": "no"},
            {"createdAt": False},
            {"text": "a\x00b"},
            {"media": []},
        ):
            self.assertEqual(self.upload([POST, dict(POST, **bad)]).status_code, 400, bad)
        self.assertEqual(self.upload([POST] * 201).status_code, 400)
        self.assertEqual(self.library()["accounts"], [])
        for query in ("uid=../", "kind=bad", "page=0", "page=1&page=2", "owner=2"):
            self.assertEqual(self.client.get(BASE + "/library?" + query).status_code, 400)
