import argparse
import json
from datetime import UTC, date, datetime, time
from pathlib import Path

from .backup import export_bundle, recover_exclusions, restore_bundle
from .backup_verify import export_database_bundle, verify_bundle
from .database import connect, migrate
from .imports import import_collection, import_gallery
from .ingest import handle, ingest_page, queue
from .portable import export_reader, verify_reader
from .xkit_import import decode_document, import_document


def main():
    cli = argparse.ArgumentParser(description="Private archive management")
    commands = cli.add_subparsers(dest="command", required=True)
    for name in ("import-json", "import-gallery", "import-collection", "backup", "restore"):
        cmd = commands.add_parser(name)
        cmd.add_argument("path", type=Path)
        if name == "backup":
            cmd.add_argument(
                "--database-dump", action="store_true", help="Include a native PostgreSQL snapshot"
            )
        if name == "restore":
            cmd.add_argument("--journal", type=Path, required=True)
        if name == "import-collection":
            cmd.add_argument("--enrich", action="store_true")
    reading = commands.add_parser("export-reader", help="Write a self-contained offline reading copy")
    reading.add_argument("path", type=Path)
    reading.add_argument("--account", help="Stable account ID or handle; export its timeline")
    commands.add_parser("verify-backup").add_argument("path", type=Path)
    commands.add_parser("verify-reader").add_argument("path", type=Path)
    commands.add_parser(
        "audit-r2",
        help="Compare R2 listings with the archive, read-only",
        description=(
            "Compare the configured R2 bucket with two read-only archive snapshots. "
            "Only object listings are requested. Duplicate hashes come from paths, "
            "and unknown objects are counted without being deleted."
        ),
    )
    commands.add_parser("reparse-failures")
    search = commands.add_parser("backfill")
    search.add_argument("handle")
    search.add_argument("since", type=date.fromisoformat)
    search.add_argument("until", type=date.fromisoformat)
    args = cli.parse_args()
    if args.command == "audit-r2":
        from .r2_audit import audit_r2

        try:
            report = audit_r2()
        except Exception:  # noqa: BLE001 - keep SDK and driver details off the console
            raise SystemExit(
                "R2 audit incomplete. Check ARCHIVE_STORAGE=r2, R2_BUCKET, database migrations "
                "and bucket list access."
            ) from None
        print(json.dumps(report))
        return
    if args.command == "verify-reader":
        print(json.dumps(verify_reader(args.path)))
        return
    if args.command == "verify-backup":
        print(json.dumps(verify_bundle(args.path)))
        return
    migrate()
    recover_exclusions()
    if args.command == "backup" and args.database_dump:
        print(json.dumps(export_database_bundle(args.path)))
        return
    with connect() as db:
        if args.command == "import-json":
            result = import_document(db, decode_document(args.path.read_text(encoding="utf-8-sig")))
        elif args.command == "import-gallery":
            result = import_gallery(db, args.path)
        elif args.command == "import-collection":
            result = import_collection(db, args.path, args.enrich)
        elif args.command == "reparse-failures":
            from .ingest import guard, normalize
            from .sources import convert

            guard(db)
            repaired = 0
            remaining = 0
            for entry in db.execute("SELECT * FROM parse_failures ORDER BY captured_at").fetchall():
                if entry["body"] is None:
                    remaining += 1
                    continue
                try:
                    posts = convert(entry["body"], entry["provider"] == "twitterapi")
                    for post in posts:
                        normalize(post)
                except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
                    remaining += 1
                    continue
                ingest_page(db, {"posts": posts}, entry["provider"])
                db.execute(
                    "DELETE FROM parse_failures WHERE scope=%s AND record_hash=%s",
                    (entry["scope"], entry["record_hash"]),
                )
                repaired += 1
            result = {"reparsed": repaired, "remaining": remaining}
        elif args.command == "export-reader":
            result = export_reader(db, args.path, args.account)
        elif args.command == "backup":
            result = export_bundle(db, args.path)
        elif args.command == "restore":
            result = restore_bundle(db, args.path, args.journal)
        else:
            if args.since >= args.until:
                cli.error("until must be after since")
            target = handle(args.handle.lstrip("@"))
            key = f"{target}:{args.since}:{args.until}"
            window = [
                int(datetime.combine(d, time.min, UTC).timestamp())
                for d in (args.since, args.until)
            ]
            queue(
                db,
                "window",
                key,
                {"handle": target, "window": window, "source": "twitterapi", "scope": "window:" + key},
            )
            result = {"queuedWindow": key}
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
