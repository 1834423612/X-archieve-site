"""Exercise connection policy with inert DSNs and the isolated test cluster."""

from unittest import TestCase
from unittest.mock import patch

from psycopg_pool import ConnectionPool

from worker import database


class DatabaseReconnect(TestCase):
    def test_direct_and_pooled_tcp_dials_have_the_same_network_bounds(self):
        url = "postgresql://db.invalid/archive?sslmode=verify-full"
        with (
            patch.dict("os.environ", {"DATABASE_URL": url}, clear=True),
            patch.object(database.psycopg, "connect") as direct,
            patch.object(database, "ConnectionPool") as factory,
        ):
            database.connect()
            with database.service_connections():
                pass
        direct.assert_called_once()
        self.assertEqual(direct.call_args.args, (url,))
        self.assertEqual(factory.call_args.args, (url,))
        options = direct.call_args.kwargs
        self.assertEqual(options, factory.call_args.kwargs["kwargs"])
        self.assertEqual(options["connect_timeout"], 5)
        self.assertEqual(options["tcp_user_timeout"], 10_000)
        self.assertEqual(options["keepalives_idle"], 20)
        self.assertLessEqual(factory.call_args.kwargs["reconnect_timeout"], 20)
        self.assertNotIn("statement_timeout", options["options"])

    def test_socket_and_explicit_libpq_settings_are_not_overridden(self):
        with (
            patch.dict("os.environ", {"PGCONNECT_TIMEOUT": "25"}, clear=True),
            patch.object(database.psycopg, "connect") as direct,
            patch.object(database, "dsn") as location,
        ):
            location.return_value = "host=/tmp/test-socket dbname=archive"
            database.connect()
            self.assertNotIn("tcp_user_timeout", direct.call_args.kwargs)
            self.assertNotIn("keepalives_idle", direct.call_args.kwargs)
            location.return_value = (
                "host=db.invalid keepalives_idle=12 tcp_user_timeout=80000"
            )
            database.connect()
            self.assertNotIn("connect_timeout", direct.call_args.kwargs)
            self.assertNotIn("tcp_user_timeout", direct.call_args.kwargs)
            self.assertNotIn("keepalives_idle", direct.call_args.kwargs)
            self.assertIn("keepalives_count", direct.call_args.kwargs)
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(
                database._tcp_options(
                    "host=db.invalid connect_timeout=42 keepalives=0"
                ),
                {"tcp_user_timeout": 10000},
            )
            self.assertIsNone(database._tcp_options("service=managed host=db.invalid"))

    def test_orphan_session_limits_are_local_to_service_and_respect_server_policy(self):
        with database.psycopg.connect(database.dsn()) as db:
            db.execute("SET idle_session_timeout = 0")
            db.execute("SET lock_timeout = 0")
            db.execute("SET idle_in_transaction_session_timeout = '5min'")
            db.commit()
            database._configure_remote(db)
            self.assertEqual(db.info.transaction_status, 0)
            self.assertEqual(db.execute("SHOW idle_session_timeout").fetchone(), ("30min",))
            self.assertEqual(db.execute("SHOW lock_timeout").fetchone(), ("12s",))
            self.assertEqual(db.execute("SHOW idle_in_transaction_session_timeout").fetchone(), ("5min",))
            db.execute("SET idle_in_transaction_session_timeout = 0")
            db.execute("SET idle_session_timeout = '2h'")
            db.commit()
            database._configure_remote(db)
            self.assertEqual(db.execute("SHOW idle_in_transaction_session_timeout").fetchone(), ("15min",))
            self.assertEqual(db.execute("SHOW idle_session_timeout").fetchone(), ("2h",))

    def test_public_page_transaction_bound_cannot_leak_to_an_export_or_override_a_dba_limit(self):
        with database.psycopg.connect(database.dsn()) as db:
            if db.info.server_version < 170000:
                self.skipTest("transaction_timeout requires PostgreSQL 17")
            db.execute("SET transaction_timeout = 0")
            db.commit()
            database._configure_remote(db)
            with db.pipeline():
                database.bound_queue_transaction(db)
                page = db.execute("SHOW transaction_timeout")
            self.assertEqual(page.fetchone(), ("10min",))
            db.commit()
            self.assertEqual(db.execute("SHOW transaction_timeout").fetchone(), ("0",))
            db.execute("SET transaction_timeout = '2min'")
            db.commit()
            database.bound_queue_transaction(db)
            self.assertEqual(db.execute("SHOW transaction_timeout").fetchone(), ("2min",))
            db.rollback()
            self.assertEqual(db.execute("SHOW transaction_timeout").fetchone(), ("2min",))

    def test_local_unconfigured_connections_do_not_change_transaction_policy(self):
        with database.psycopg.connect(database.dsn()) as db:
            database.bound_queue_transaction(db)
            self.assertEqual(db.info.transaction_status, 0)

    def test_wake_discards_only_idle_sessions_then_checks_the_replacement(self):
        with (
            patch.object(database, "time", return_value=1000) as clock,
            ConnectionPool(
                database.dsn(),
                min_size=1,
                max_size=1,
                timeout=5,
                open=False,
                configure=database._idle,
                check=database._check_session,
                reset=database._reset_session,
            ) as pool,
        ):
            pool.wait(5)
            with pool.connection() as active:
                clock.return_value += 1800
                self.assertEqual(active.execute("SELECT 1").fetchone(), (1,))
            pool.wait(5)
            with pool.connection() as healthy:
                self.assertIs(healthy, active)
            pool.wait(5)
            clock.return_value += 1800
            with pool.connection() as replacement:
                self.assertIsNot(replacement, healthy)
                self.assertTrue(healthy.closed)
                self.assertEqual(replacement.execute("SELECT 2").fetchone(), (2,))
            # A disconnect can also happen inside the idle threshold. Keep
            # the live checkout probe even when a session is recent.
            pool.wait(5)
            replacement.close()
            with pool.connection() as fresh:
                self.assertIsNot(fresh, replacement)
                self.assertEqual(fresh.execute("SELECT 3").fetchone(), (3,))
