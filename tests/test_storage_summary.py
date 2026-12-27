from contextlib import nullcontext
from unittest import TestCase
from unittest.mock import patch

from worker.api import app
from worker.database import connect
from worker.ingest import ingest_page


class StorageSummaryTest(TestCase):
    def test_verified_bytes_counted_once_even_with_multiple_references_and_replicas(
        self,
    ):
        with connect() as db, patch("worker.api.connect", return_value=nullcontext(db)):
            client = app.test_client()
            initial = client.get("/api/storage")
            self.assertEqual(initial.status_code, 200)
            self.assertEqual(initial.json["bytes"], 0)
            posts = [
                {
                    "id": str(pid),
                    "author": {"id": "42"},
                    "text": "archive",
                    "media": [
                        {
                            "kind": "image",
                            "url": f"https://pbs.twimg.com/media/{pid}.jpg",
                        }
                    ],
                }
                for pid in (101, 102)
            ]
            ingest_page(db, {"posts": posts})
            sha = "b" * 64
            db.execute(
                "INSERT INTO objects(sha256,size_bytes,content_type) VALUES (%s,123,'image/jpeg')",
                (sha,),
            )
            for backend, store, method, retired in [
                ("r2", "cloud", "sha256_readback", False),
                ("local", "disk", "local_sha256", False),
                ("local", "gone", "local_sha256", True),
            ]:
                db.execute(
                    """INSERT INTO object_replicas(object_sha256,backend,storage_name,location_key,state,verification_method,stored_at,verified_at,retired)
                VALUES (%s,%s,%s,%s,'verified',%s,now(),now(),%s)""",
                    (sha, backend, store, store, method, retired),
                )
            db.execute(
                "UPDATE media_variants SET object_sha256=%s,state='verified',verified_at=now() WHERE source_url LIKE 'https://pbs.twimg.com/media/10%%'",
                (sha,),
            )
            self.assertEqual(
                client.get("/api/storage").json,
                dict(
                    bytes=123,
                    files=1,
                    references=2,
                    sharedFiles=1,
                    savedBytes=123,
                    images=1,
                    videos=0,
                    replicas=2,
                    replicaBytes=246,
                    r2Bytes=123,
                    localBytes=123,
                ),
            )
            db.rollback()
