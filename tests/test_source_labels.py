"""Source label schema rehearsal. Never touch an existing deployment."""

from pathlib import Path
from unittest import TestCase

from psycopg.errors import CheckViolation, LockNotAvailable

from worker.database import connect

MIGRATION = (Path(__file__).resolve().parents[1] / "db" / "096_public_source_keys.sql").read_text()


class PublicLabelMigration(TestCase):
    def test_previous_rows_survive_and_only_opaque_peer_labels_are_allowed(self):
        db = connect()
        self.addCleanup(db.close)
        self.addCleanup(db.rollback)
        db.execute("SET LOCAL search_path = pg_temp")
        for table in ("timeline_health", "queue_source_minutes", "queue_job_sources"):
            options = "'official','mirror'" + ("" if table == "timeline_health" else ",'pool'")
            db.execute(f"CREATE TEMP TABLE {table} (source text NOT NULL CHECK (source IN ({options})))")
            db.execute(f"INSERT INTO {table} VALUES ('official'),('mirror')")
        db.execute(MIGRATION)
        for table in ("timeline_health", "queue_source_minutes", "queue_job_sources"):
            self.assertEqual(db.execute(f"SELECT count(*) n FROM {table}").fetchone()["n"], 2)
            db.execute(f"INSERT INTO {table} VALUES ('node_abcdef123456')")
            for invalid in ("node_a", "node_abcdef1234567", "node_ABCDEF123456", "fxembed_node:east",
                            "https://east.example.org", "private_fx", "node_abcdef123456\n"):
                with self.subTest(table=table, invalid=invalid), self.assertRaises(CheckViolation), db.transaction():
                    db.execute(f"INSERT INTO {table} VALUES (%s)", (invalid,))
            self.assertEqual(db.execute(f"SELECT count(*) n FROM {table}").fetchone()["n"], 3)

    def test_conflict_on_the_last_relation_releases_every_lock_and_keeps_all_checks(self):
        # Emulate the migration runner in an isolated test DB. A default
        # ACCESS SHARE reader on the last table must cancel this entire turn.
        with connect() as reader, connect() as writer, connect() as verifier:
            if not reader.execute("SELECT starts_with(current_database(),'xarchive_test_') ok").fetchone()["ok"]:
                self.skipTest("requires an isolated xarchive_test database")
            before = reader.execute("SELECT count(*) n FROM queue_job_sources").fetchone()
            writer.execute("SET LOCAL statement_timeout='2s'")
            with self.assertRaises(LockNotAvailable), writer.transaction():
                writer.execute(MIGRATION)
            verifier.execute("LOCK TABLE timeline_health, queue_source_minutes IN ACCESS EXCLUSIVE MODE NOWAIT")
            self.assertEqual(reader.execute("SELECT count(*) n FROM queue_job_sources").fetchone(), before)
            checks = verifier.execute("""
                SELECT count(*) n FROM pg_constraint WHERE convalidated AND contype='c'
                 AND conrelid IN ('timeline_health'::regclass, 'queue_source_minutes'::regclass,
                                 'queue_job_sources'::regclass)
                 AND conname IN ('timeline_health_source_check','queue_source_minutes_source_check',
                                 'queue_job_sources_source_check')
            """).fetchone()["n"]
            self.assertEqual(checks, 3)
