import tempfile
import unittest
from unittest.mock import patch

import psycopg

from worker.database import connect
from worker.ingest import ingest_page

AUTHOR = {
    "id": "9160",
    "handle": "myself",
    "avatar": "https://image.example/p.png",
    "banner": "https://image.example/b.png",
}


def photo_post(pid):
    return {
        "id": pid,
        "author": AUTHOR,
        "text": "test!",
        "media": [{"kind": "image", "url": f"https://image.example/{pid}.jpg"}],
        "_evidence": {"id": pid},
    }


class IngestBatchTest(unittest.TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)

    @unittest.skipUnless(psycopg.Pipeline.is_supported(), "libpq lacks pipelines")
    def test_distinct_profile_assets_do_not_flush_per_author(self):
        posts = [
            {"id": str(50100 + i), "author": {**AUTHOR, "id": str(50200 + i), "handle": f"user{i}"}}
            for i in range(20)
        ]
        for _ in range(2):
            with tempfile.TemporaryFile() as trace:
                self.db.pgconn.trace(trace.fileno())
                try:
                    ingest_page(self.db, {"posts": posts}, "fxembed")
                finally:
                    self.db.pgconn.untrace()
                trace.seek(0)
                barriers = sum(b"\tReadyForQuery" in line or b"\tFlush" in line for line in trace)
            self.assertLess(barriers, 15)
            self.assertEqual(self.db.execute("SELECT count(*) n FROM jobs").fetchone()["n"], 40)
            self.assertEqual(self.db.execute("SELECT count(*) n FROM handle_history").fetchone()["n"], 20)

    @unittest.skipUnless(psycopg.Pipeline.is_supported(), "libpq lacks pipelines")
    def test_shared_author_page_bounds_protocol_syncs(self):
        posts = [photo_post(str(12060 + i)) for i in range(20)]
        with tempfile.TemporaryFile() as trace:
            self.db.pgconn.trace(trace.fileno())
            try:
                ingest_page(self.db, {"posts": posts}, "fxembed")
            finally:
                self.db.pgconn.untrace()
            trace.seek(0)
            # Count server protocol barriers, including explicit pipeline flushes.
            barriers = sum(b"\tReadyForQuery" in line or b"\tFlush" in line for line in trace)
        self.assertLess(barriers, 35)
        self.assertEqual(self.db.execute("SELECT count(*) n FROM jobs").fetchone()["n"], 22)
        self.assertEqual(
            self.db.execute("SELECT count(*) n FROM source_records").fetchone()["n"], 20
        )

    def test_ordered_revisions_profile_changes_and_excluded_invalid_record(self):
        self.db.execute("INSERT INTO exclusions(post_id) VALUES ('12101')")
        first = photo_post("12100")
        changed = {
            **AUTHOR,
            "handle": "renamed",
            "avatar": "https://image.example/new.png",
        }
        posts = [
            first,
            {"id": "12101", "author": "invalid"},
            {
                **first,
                "author": changed,
                "text": "short",
                "media": [],
                "complete": False,
            },
            {**first, "text": "  ", "media": []},
        ]
        result = ingest_page(self.db, {"posts": posts}, "fxembed")
        self.assertEqual(result, {"saved": 3, "excluded": 1})
        self.assertEqual(
            self.db.execute("SELECT handle FROM handle_history ORDER BY history_id").fetchall(),
            [{"handle": "myself"}, {"handle": "renamed"}, {"handle": "myself"}],
        )
        self.assertEqual(
            self.db.execute("SELECT ordinal FROM source_records ORDER BY ordinal").fetchall(),
            [{"ordinal": 0}, {"ordinal": 2}, {"ordinal": 3}],
        )
        self.assertEqual(
            self.db.execute(
                """SELECT full_text, version_id=selected_version_id AS selected FROM posts
                   JOIN post_versions USING(post_id) ORDER BY version_id"""
            ).fetchall(),
            [
                {"full_text": "test!", "selected": True},
                {"full_text": "short", "selected": False},
            ],
        )
        self.assertEqual(self.db.execute("SELECT count(*) n FROM jobs").fetchone()["n"], 5)

    def test_duplicate_sightings_keep_evidence_without_rewriting_version_or_attachment(self):
        page = {"posts": [photo_post("12001")]}

        def snapshot():
            return self.db.execute(
                """SELECT v.ctid::text AS version, s.ctid::text AS slot, s.slot_id, v.version_id
                   FROM posts p JOIN post_versions v ON p.selected_version_id=v.version_id
                   JOIN media_slots s ON s.post_version_id=v.version_id AND s.role='attachment'
                   WHERE p.post_id='12001'"""
            ).fetchone()

        ingest_page(self.db, page, "fxembed")
        before = snapshot()
        self.assertTrue(before)
        ingest_page(self.db, page, "fxembed")
        self.assertEqual(snapshot(), before)
        self.assertEqual(self.db.execute("SELECT count(*) n FROM source_records").fetchone()["n"], 2)
        # Re-observing the same body still repairs an incomplete media queue.
        self.db.execute("DELETE FROM jobs WHERE media_variant_id IN (SELECT variant_id FROM media_variants WHERE slot_id=%s)",
                        (before["slot_id"],))
        self.db.execute("DELETE FROM media_variants WHERE slot_id=%s", (before["slot_id"],))
        ingest_page(self.db, page, "fxembed")
        self.assertEqual(snapshot(), before)
        self.assertEqual(self.db.execute(
            """SELECT count(*) n FROM jobs j JOIN media_variants v ON j.media_variant_id=v.variant_id
               WHERE v.slot_id=%s AND j.job_type='download'""", (before["slot_id"],)
        ).fetchone()["n"], 1)

    def test_sparse_repeat_across_batches_reuses_the_same_version_and_jobs(self):
        first = photo_post("12500")
        posts = [first, *({"id": str(12501 + i), "author": AUTHOR} for i in range(70))]
        posts.append({"id": "12500", "author": AUTHOR})
        ingest_page(self.db, {"posts": posts})
        self.assertEqual(
            self.db.execute("SELECT full_text FROM post_versions WHERE post_id='12500'").fetchall(),
            [{"full_text": "test!"}],
        )
        self.assertEqual(self.db.execute("SELECT count(*) n FROM jobs").fetchone()["n"], 3)

    def test_profile_binding_does_not_create_receipts_for_stale_leases(self):
        from worker.ingest import save_public_profile

        self.db.execute("""INSERT INTO targets(handle,user_id,source,state) VALUES
            ('changed','8','fxembed','syncing'), ('stopped','9','fxembed','disabled')""")
        for handle in ("unknown", "changed", "stopped"):
            with self.subTest(handle=handle), self.assertRaisesRegex(ValueError, "Tracked account"):
                save_public_profile(self.db, handle, {"id": "9", "screen_name": handle})
        for table in ("fetch_runs", "raw_responses", "users"):
            self.assertIsNone(self.db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone())

    def test_deferred_write_error_rolls_back_entire_page(self):
        self.db.execute("ALTER TABLE captured_items ADD CHECK (ordinal < 1)")
        with self.assertRaises(psycopg.errors.CheckViolation), self.db.transaction():
            ingest_page(self.db, {"posts": [photo_post("12301"), photo_post("12302")]})
        for table in ("posts", "raw_responses", "jobs", "users"):
            self.assertIsNone(self.db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone())

    def test_pipeline_unavailable_keeps_only_downloadable_variants_queued(self):
        post = photo_post("12401")
        post["media"].append({"kind": "video", "alt": "no URL"})
        with patch.object(psycopg.Pipeline, "is_supported", return_value=False):
            ingest_page(self.db, {"posts": [post, post]})
        self.assertEqual(
            self.db.execute(
                """SELECT slot_index,alt_text,state FROM media_slots JOIN media_variants USING(slot_id)
                   WHERE role='attachment' ORDER BY slot_index"""
            ).fetchall(),
            [
                {"slot_index": 0, "alt_text": None, "state": "queued"},
                {"slot_index": 1, "alt_text": "no URL", "state": "unavailable"},
            ],
        )
        self.assertEqual(self.db.execute("SELECT count(*) n FROM jobs").fetchone()["n"], 3)
