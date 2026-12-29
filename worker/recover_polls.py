"""One-off projection for old FxEmbed captures. No network fetches."""

import argparse
from contextlib import nullcontext

from psycopg import Pipeline

from .database import connect
from .polls import recover


def candidates(db):
    return [row["post_id"] for row in db.execute(
        """SELECT DISTINCT s.post_id FROM source_records s
           JOIN posts p USING(post_id)
           JOIN post_versions v ON p.selected_version_id=v.version_id
           WHERE jsonb_typeof(s.body#>'{poll,choices}')='array'
             AND v.rich_text->'poll' IS NULL AND NOT p.is_stub
             AND s.body->>'id'=p.post_id AND s.body#>>'{author,id}'=p.author_user_id
             AND NOT EXISTS (SELECT FROM exclusions e WHERE e.post_id=p.post_id)"""
    )]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Fill missing poll snapshots")
    args = parser.parse_args()
    with connect() as db:
        with db.transaction():
            ids = candidates(db)
        print("Candidates:", len(ids))
        if not args.apply:
            return
        saved = 0
        for i in range(0, len(ids), 14):
            with db.transaction():
                db.execute("SET LOCAL lock_timeout='18s'")
                with db.pipeline() if Pipeline.is_supported() else nullcontext():
                    saved += recover(db, ids[i : i + 14])
        print("Restored:", saved)


if __name__ == "__main__":
    main()
