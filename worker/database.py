import os
from pathlib import Path

import psycopg
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parents[1]


def connect():
    dsn = os.getenv("DATABASE_URL") or make_conninfo(
        host=str(ROOT / ".runtime/socket"), port=55432, user="archive", dbname="postgres"
    )
    return psycopg.connect(
        dsn, row_factory=dict_row, options="-c search_path=xarchive,public -c timezone=UTC"
    )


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
