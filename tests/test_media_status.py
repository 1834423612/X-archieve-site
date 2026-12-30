"""Only archived, readable attachments can be resolved by polling a page."""

import unittest
from contextlib import nullcontext
from unittest.mock import patch

from worker.api import app
from worker.database import connect
from worker.ingest import ingest_page


class MediaStatusTest(unittest.TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.connect = self.enterContext(
            patch("worker.api.connect", return_value=nullcontext(self.db))
        )
        self.enterContext(
            patch("worker.sources.request_json", side_effect=AssertionError)
        )
        self.enterContext(patch("worker.api.open_object", side_effect=AssertionError))
        self.client = app.test_client()

    def save(self, pid="70", count=1, **extra):
        post = {
            "id": pid,
            "author": {"id": "7", "handle": "reader"},
            "text": "Local post",
            "media": [
                {"kind": "image", "url": f"https://pbs.twimg.com/media/{pid}-{i}.jpg"}
                for i in range(count)
            ],
            **extra,
        }
        ingest_page(
            self.db, {"posts": [post]}, "fxembed", endpoint="fxembed-v2-conversation"
        )
        return [
            row["id"]
            for row in self.db.execute(
                """SELECT variant_id::text id FROM media_variants JOIN media_slots USING(slot_id)
                JOIN post_versions ON version_id=post_version_id
                WHERE post_id=%s ORDER BY slot_index""",
                (pid,),
            )
        ]

    def check(self, *ids):
        response = self.client.get("/api/media-status?ids=" + ",".join(ids))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "private, no-store")
        self.assertNotIn(b"pbs.twimg.com", response.data)
        self.assertNotIn(b"SECRET", response.data)
        return response.json["media"]

    def test_pending_status_tracks_actual_job_and_matches_feed_and_history(self):
        ids = self.save(count=6)
        self.db.execute(
            """UPDATE jobs SET state='leased',lease_owner='SECRET',lease_until=now()+interval '1 hour'
               WHERE media_variant_id=%s""",
            (ids[1],),
        )
        self.db.execute(
            """UPDATE media_variants SET state='failed',last_error_message='SECRET'
               WHERE variant_id IN (%s,%s)""",
            (ids[2], ids[3]),
        )
        self.db.execute(
            "UPDATE jobs SET state='dead_letter' WHERE media_variant_id=%s", (ids[3],)
        )
        self.db.execute(
            "UPDATE jobs SET state='paused' WHERE media_variant_id=%s", (ids[4],)
        )
        self.db.execute(
            "UPDATE media_variants SET state='unavailable' WHERE variant_id=%s",
            (ids[5],),
        )
        before = self.db.execute("SELECT * FROM jobs ORDER BY job_id").fetchall()
        with patch.object(self.db, "execute", wraps=self.db.execute) as execute:
            results = self.check(*ids, *ids)
            self.assertEqual(execute.call_count, 1)
        statuses = [
            "queued",
            "downloading",
            "retrying",
            "failed",
            "paused",
            "unavailable",
        ]
        self.assertEqual([m["status"] for m in results], statuses)
        self.assertTrue(all(m["url"] is None for m in results))
        for row in results:
            self.assertEqual(
                set(row), {"id", "status", "url", "width", "height", "duration"}
            )
        for post in [
            self.client.get("/api/feed").json["posts"][0],
            self.client.get("/api/posts/70").json["versions"][0],
        ]:
            self.assertEqual([m["status"] for m in post["media"]], statuses)
        self.assertEqual(
            self.db.execute("SELECT * FROM jobs ORDER BY job_id").fetchall(), before
        )

    def test_sidebar_counts_slots_once_and_requires_all_mandatory_variants_on_active_replicas(self):
        def counts():
            data = self.client.get("/api/status?summary=sidebar").json
            return data["discoveredMedia"], data["verifiedMedia"]

        total, ready = counts()
        first, second, _, optional = self.save(count=4)
        digest = "8" * 64
        self.db.execute("INSERT INTO objects(sha256,size_bytes,content_type) VALUES (%s,12,'image/jpeg')", (digest,))
        self.db.execute(
            """UPDATE media_variants SET state='verified',verified_at=now(),object_sha256=%s
               WHERE variant_id IN (%s,%s,%s)""", (digest, first, second, optional),
        )
        self.db.execute("UPDATE media_variants SET required_for_slot=false WHERE variant_id=%s", (optional,))
        self.db.execute(
            """INSERT INTO media_variants(slot_id,variant_key,response_id,source_url_observed_at)
               SELECT slot_id,'missing',response_id,now() FROM media_variants WHERE variant_id=%s""", (second,),
        )
        self.assertEqual(counts(), (total + 4, ready))
        for name in ("disk-one", "disk-two"):
            self.db.execute(
                """INSERT INTO object_replicas(object_sha256,backend,storage_name,location_key,state,
                   verification_method,stored_at,verified_at)
                   VALUES (%s,'local',%s,'copy','verified','local_sha256',now(),now())""", (digest, name),
            )
            self.assertEqual(counts(), (total + 4, ready + 1))
        self.db.execute(
            """UPDATE media_variants SET required_for_slot=false WHERE variant_key='missing'
               AND slot_id=(SELECT slot_id FROM media_variants WHERE variant_id=%s)""", (second,),
        )
        self.assertEqual(counts(), (total + 4, ready + 2))
        self.db.execute("UPDATE object_replicas SET retired=true WHERE object_sha256=%s", (digest,))
        self.assertEqual(counts(), (total + 4, ready))

    def test_verified_requires_a_live_replica_and_only_returns_a_local_url(self):
        (vid,) = self.save()
        digest = "9" * 64
        self.db.execute(
            "INSERT INTO objects(sha256,size_bytes,content_type) VALUES (%s,12,'image/jpeg')",
            (digest,),
        )
        self.db.execute(
            """UPDATE media_variants SET state='verified',verified_at=now(),object_sha256=%s,
               width=1920,height=1080 WHERE variant_id=%s""",
            (digest, vid),
        )
        self.db.execute(
            "UPDATE jobs SET state='succeeded' WHERE media_variant_id=%s", (vid,)
        )
        self.db.execute(
            """INSERT INTO object_replicas(object_sha256,backend,storage_name,location_key,state,
               verification_method,stored_at,verified_at,retired)
               VALUES (%s,'local','disk','SECRET','verified','local_sha256',now(),now(),true)""",
            (digest,),
        )
        (item,) = self.check(vid)
        self.assertEqual(item["status"], "missing")
        self.assertIsNone(item["url"])
        self.db.execute(
            "UPDATE object_replicas SET retired=false WHERE object_sha256=%s", (digest,)
        )
        (item,) = self.check(vid)
        self.assertEqual(
            item,
            {
                "id": vid,
                "url": "/api/media/" + vid,
                "status": "ready",
                "width": 1920,
                "height": 1080,
                "duration": None,
            },
        )
        self.assertEqual(
            self.client.get("/api/posts/70").json["post"]["media"][0]["url"],
            item["url"],
        )

    def test_excludes_hidden_and_unapproved_private_posts(self):
        (private,) = self.save("71", _evidence={"author": {"protected": True}})
        (restricted,) = self.save("72")
        (ignored,) = self.save("73")
        self.db.execute("UPDATE posts SET availability='restricted' WHERE post_id='72'")
        self.db.execute(
            "UPDATE media_variants SET required_for_slot=false,state='not_selected' WHERE variant_id=%s",
            (ignored,),
        )
        self.assertEqual(
            self.check(private, restricted, ignored, "9223372036854775807"), []
        )
        self.db.execute(
            """INSERT INTO private_fx_progress(job_id,kind,subject,author_uid)
               VALUES(123,'timeline','reader','7')"""
        )
        self.db.execute("INSERT INTO private_fx_items(job_id,post_id) VALUES(123,'71')")
        self.assertEqual(
            [row["id"] for row in self.check(private, restricted, ignored)], [private]
        )

    def test_limits_and_access_checks_happen_before_database_reads(self):
        base = "/api/media-status"
        for query in [
            "",
            "?ids=",
            "?ids=0",
            "?ids=01",
            "?ids=2,",
            "?ids=3&ids=4",
            "?ids=9223372036854775808",
            "?ids=5%20",
            "?ids=" + ",".join(["1"] * 65),
        ]:
            self.assertEqual(self.client.get(base + query).status_code, 400, query)
        with patch.dict("os.environ", {"ARCHIVE_PASSWORD": "fixture"}):
            self.assertEqual(self.client.get(base + "?ids=1").status_code, 401)
        self.assertEqual(
            self.client.get(
                base + "?ids=1", headers={"Origin": "https://other.test"}
            ).status_code,
            403,
        )
        self.connect.assert_not_called()
