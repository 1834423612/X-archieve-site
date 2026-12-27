import os
import ssl
from contextlib import contextmanager
from pathlib import Path

import psycopg
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

ROOT = Path(__file__).resolve().parents[1]

# Binary psycopg can bundle an OpenSSL built with a different default CA
# directory from Python's. Keep libpq's sslrootcert=system verification and
# honor any trust bundle explicitly configured by the operator.
if "SSL_CERT_FILE" not in os.environ and (bundle := ssl.get_default_verify_paths().cafile):
    os.environ["SSL_CERT_FILE"] = bundle


_pool = None
_options = dict(row_factory=dict_row, options="-c search_path=xarchive,public -c timezone=UTC")


def dsn():
    return os.getenv("DATABASE_URL") or make_conninfo(
        host=str(ROOT / ".runtime/socket"), port=55432, user="archive", dbname="postgres"
    )


def connect():
    if _pool is not None:
        return _pool.connection()
    return psycopg.connect(dsn(), **_options)


def _reset_session(conn):
    # An interrupted export or object upload may still own a session-level lock.
    with conn.transaction():
        conn.execute("SELECT pg_advisory_unlock_all()")


@contextmanager
def service_connections():
    """Share a bounded set of TLS sessions across HTTP requests and queue lanes."""
    global _pool
    if _pool is not None:
        raise RuntimeError("The archive connection pool is already running")
    with ConnectionPool(
        dsn(),
        kwargs=_options,
        min_size=3,
        max_size=12,
        max_idle=120,
        timeout=12,
        check=ConnectionPool.check_connection,
        reset=_reset_session,
        open=False,
    ) as pool:
        _pool = pool
        try:
            yield pool
        finally:
            _pool = None


def migrate():
    with connect() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(735399400)")
        conn.execute("CREATE TABLE IF NOT EXISTS public.xarchive_migrations (name text PRIMARY KEY)")
        for path in sorted((ROOT / "db").glob("*.sql")):
            if conn.execute(
                "SELECT 1 FROM public.xarchive_migrations WHERE name=%s", (path.name,)
            ).fetchone():
                continue
            sql = path.read_text()
            # The kit is a standalone psql script. Keep its original file intact,
            # and let the migration runner own the transaction.
            sql = "\n".join(
                line for line in sql.splitlines() if line.strip() not in {"BEGIN;", "COMMIT;"}
            )
            conn.execute(sql)
            conn.execute("INSERT INTO public.xarchive_migrations VALUES (%s)", (path.name,))


if __name__ == "__main__":
    migrate()
