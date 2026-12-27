import unittest
from unittest.mock import patch

from psycopg import OperationalError

from worker.api import app
from worker.database import connect, service_connections


class ServiceConnectionsTest(unittest.TestCase):
    def test_checkout_isolated_and_available_after_error(self):
        with service_connections() as pool:
            pool.wait(10)
            with self.assertRaises(RuntimeError):
                with service_connections():
                    pass
            for _ in range(5):
                with self.assertRaises(ValueError):
                    with connect() as db:
                        db.execute("SET LOCAL TIME ZONE 'America/New_York'")
                        db.execute("SELECT pg_advisory_lock(731200292)")
                        raise ValueError("aborted operation")
                with connect() as db:
                    row = db.execute(
                        """SELECT current_setting('TimeZone') zone,
                            current_schema() schema, count(*) locks
                            FROM pg_locks WHERE pid=pg_backend_pid() AND locktype='advisory'"""
                    ).fetchone()
                    self.assertEqual(row, {"zone": "UTC", "schema": "xarchive", "locks": 0})
        self.assertTrue(pool.closed)
        with connect() as direct:
            self.assertEqual(direct.execute("SELECT 1 AS ok").fetchone()["ok"], 1)

    def test_database_disconnect_returns_retryable_response(self):
        with patch("worker.api.connect", side_effect=OperationalError("private diagnostic")):
            response = app.test_client().get("/api/accounts")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.headers["Retry-After"], "5")
        self.assertNotIn("private diagnostic", response.text)
