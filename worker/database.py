import os
import ssl
from contextlib import contextmanager
from pathlib import Path
from time import time

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from .media_queue import MAX_MEDIA_SESSIONS, lane_count, pool_workers, source_workers

ROOT = Path(__file__).resolve().parents[1]

# Binary psycopg can bundle an OpenSSL built with a different default CA
# directory from Python's. Keep libpq's sslrootcert=system verification and
# honor any trust bundle explicitly configured by the operator.
if "SSL_CERT_FILE" not in os.environ and (bundle := ssl.get_default_verify_paths().cafile):
    os.environ["SSL_CERT_FILE"] = bundle


_pool = None
_options = {"row_factory": dict_row, "options": "-c search_path=xarchive,public -c timezone=UTC"}
_IDLE_LIMIT = 120


def dsn():
    return os.getenv("DATABASE_URL") or make_conninfo(
        host=str(ROOT / ".runtime/socket"), port=55432, user="archive", dbname="postgres"
    )


def _tcp_options(url):
    # Pool checkout deadlines do not bound TLS setup or an unacknowledged
    # packet on a stale socket. Leave local sockets and explicit libpq policy
    # alone. No query timeout: valid archive operations can take minutes.
    params = conninfo_to_dict(url)
    if params.get("service") or os.getenv("PGSERVICE"):
        # A libpq service file may already supply any of these settings.
        return None
    host = params.get("host", os.getenv("PGHOST", ""))
    if not params.get("hostaddr", os.getenv("PGHOSTADDR")) and not any(
        h and not h.startswith(("/", "@")) for h in host.split(",")
    ):
        return None
    defaults = {"tcp_user_timeout": 10_000}  # milliseconds, unlike connect_timeout
    if not os.getenv("PGCONNECT_TIMEOUT"):
        defaults["connect_timeout"] = 5
    if params.get("keepalives") != "0":
        defaults.update(keepalives_idle=20, keepalives_interval=5, keepalives_count=3)
    return {k: v for k, v in defaults.items() if k not in params}


def connect():
    if _pool is not None:
        return _pool.connection()
    url = dsn()
    return psycopg.connect(url, **_options, **(_tcp_options(url) or {}))


def _idle(conn):
    conn._archive_idle_since = time()


def _configure_remote(conn):
    # A TLS proxy can keep the server-side connection alive after a laptop
    # vanishes. Bound abandoned locks for this pool only, preserving any
    # existing non-zero database/role limits and allowing long active SQL.
    with conn.transaction():
        conn.execute("""
            SELECT set_config(setting, fallback, false)
            FROM (VALUES ('idle_in_transaction_session_timeout', '15min'),
                         ('idle_session_timeout', '30min'),
                         ('lock_timeout', '12s')) AS defaults(setting, fallback)
            WHERE current_setting(setting) = '0'
        """)
    _idle(conn)


def _check_session(conn):
    # min_size connections can outlive max_idle. Wall time includes laptop
    # sleep. Only replace idle sessions, never replay a transaction.
    if time() - conn._archive_idle_since >= _IDLE_LIMIT:
        conn.close()
        raise psycopg.OperationalError("Expired idle archive connection")
    ConnectionPool.check_connection(conn)


def _reset_session(conn):
    # An interrupted export or object upload may still own a session-level lock.
    # This single statement needs no extra BEGIN/COMMIT over a remote link.
    previous = conn.autocommit
    conn.autocommit = True
    try:
        conn.execute("SELECT pg_advisory_unlock_all()")
    finally:
        conn.autocommit = previous
    if hasattr(conn, "_archive_idle_since"):
        _idle(conn)


@contextmanager
def service_connections():
    """Share a bounded set of TLS sessions across HTTP requests and queue lanes."""
    global _pool
    if _pool is not None:
        raise RuntimeError("The archive connection pool is already running")
    url = dsn()
    tcp = _tcp_options(url)
    with ConnectionPool(
        url,
        kwargs={**_options, **(tcp or {})},
        min_size=3,
        # Each read lane (including the optional mirror) may reserve a second
        # session for quota/lease checks while holding its job connection.
        # Keep a separate budget for HTTP, exports and maintenance.
        max_size=12 + min(MAX_MEDIA_SESSIONS, lane_count()) + 2 * (source_workers() + pool_workers() + 1),
        max_idle=_IDLE_LIMIT,
        timeout=12,
        reconnect_timeout=15,
        configure=_configure_remote if tcp is not None else None,
        check=_check_session if tcp is not None else ConnectionPool.check_connection,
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
