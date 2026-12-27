from contextlib import nullcontext
from datetime import UTC, datetime
from unittest import TestCase
from unittest.mock import patch

from worker.api import app
from worker.database import connect
from worker.ingest import ingest_page


class StorageSummaryTest(TestCase):
    def summary(self, client, day=14):
        with patch("worker.api.datetime") as clock:
            clock.now.return_value = datetime(2027, 3, day, tzinfo=UTC)
            response = client.get("/api/storage")
        self.assertEqual(response.status_code, 200)
        return response.json

    def test_verified_bytes_counted_once_even_with_multiple_references_and_replicas(
        self,
    ):
        with connect() as db, patch("worker.api.connect", return_value=nullcontext(db)):
            client = app.test_client()
            initial = self.summary(client)
            self.assertEqual(initial["bytes"], 0)
            self.assertEqual(initial["r2Cost"]["billableGB"], 0)
            self.assertEqual(initial["r2Cost"]["monthlyUSD"], 0)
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
                ("r2", "retired", "sha256_readback", True),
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
                self.summary(client),
                {
                    "bytes": 123,
                    "files": 1,
                    "references": 2,
                    "sharedFiles": 1,
                    "savedBytes": 123,
                    "images": 1,
                    "videos": 0,
                    "replicas": 2,
                    "replicaBytes": 246,
                    "r2Bytes": 123,
                    "localBytes": 123,
                    "r2Cost": {
                        "storedBytes": 246,
                        "reclaimableBytes": 123,
                        "reclaimableFiles": 1,
                        "billableGB": 1,
                        "rateUSD": 0.015,
                        "monthlyUSD": 0.015,
                        "currency": "USD",
                        "storageClass": "Standard",
                    },
                },
            )
            db.execute(
                "UPDATE object_replicas SET state='missing' WHERE storage_name='cloud'"
            )
            local = self.summary(client)
            self.assertEqual(local["r2Bytes"], 0)
            self.assertEqual(local["r2Cost"]["reclaimableFiles"], 1)
            # A retired last copy cannot be reclaimed, even when a media
            # variant is not yet verified and the reader no longer lists it.
            db.execute(
                "UPDATE media_variants SET state='stored' WHERE object_sha256=%s",
                (sha,),
            )
            db.execute("UPDATE object_replicas SET state='missing' WHERE NOT retired")
            last = self.summary(client)
            self.assertEqual(last["files"], 0)
            self.assertEqual(last["r2Cost"]["storedBytes"], 123)
            self.assertEqual(last["r2Cost"]["reclaimableFiles"], 0)
            db.rollback()

    def test_physical_storage_includes_unlinked_copies_and_protects_raw_and_job_references(
        self,
    ):
        with connect() as db, patch("worker.api.connect", return_value=nullcontext(db)):
            client = app.test_client()
            orphan, raw, job = ("c" * 64, "d" * 64, "e" * 64)
            db.execute(
                """INSERT INTO objects(sha256,size_bytes)
                   VALUES (%s,500000000),(%s,999999999),(%s,2)""",
                (orphan, raw, job),
            )
            db.execute(
                """INSERT INTO object_replicas(object_sha256,backend,storage_name,location_key,state,verification_method,stored_at,verified_at,retired)
                   SELECT %s,'r2','cloud',key,'verified','sha256_readback',now(),now(),retired
                   FROM (VALUES ('live',false),('old',true)) copies(key,retired)""",
                (orphan,),
            )
            db.execute(
                """INSERT INTO object_replicas(object_sha256,backend,storage_name,location_key)
                   VALUES (%s, 'r2','cloud','pending')""",
                (orphan,),
            )
            cost = self.summary(client)["r2Cost"]
            self.assertEqual(cost["storedBytes"], 1_000_000_000)
            self.assertEqual(cost["billableGB"], 1)
            self.assertEqual(cost["reclaimableFiles"], 2)
            db.execute(
                """INSERT INTO object_replicas(object_sha256,backend,storage_name,location_key,state,verification_method,stored_at,verified_at,retired)
                   VALUES (%s,'r2','cloud','raw','verified','sha256_readback',now(),now(),true),
                          (%s,'r2','cloud','job','verified','sha256_readback',now(),now(),false)""",
                (raw, job),
            )
            db.execute(
                """WITH run AS (
                       INSERT INTO fetch_runs(source_name,source_version,purpose)
                       VALUES ('fixture','1','import') RETURNING run_id
                   ) INSERT INTO raw_responses(run_id,endpoint_name,body_object_sha256,body_sanitization_version)
                     SELECT run_id,'test',%s,'1' FROM run""",
                (raw,),
            )
            db.execute(
                """INSERT INTO jobs(job_type,dedupe_key,object_sha256)
                   VALUES ('test','1',%s),('test','2',%s)""",
                (job, job),
            )
            before = self.summary(client)["r2Cost"]
            self.assertEqual(before["storedBytes"], 2_000_000_001)
            self.assertEqual(before["billableGB"], 3)
            self.assertEqual(before["reclaimableFiles"], 2)
            self.assertEqual(before["reclaimableBytes"], 1_000_000_000)
            self.assertEqual(before["monthlyUSD"], 0.045)
            after = self.summary(client, 15)["r2Cost"]
            self.assertEqual(after["rateUSD"], 0.0185)
            self.assertEqual(after["monthlyUSD"], 0.0555)
            db.rollback()
