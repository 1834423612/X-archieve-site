import argparse
import json
from datetime import date, datetime, time, timezone
from pathlib import Path

from .backup import export_bundle, recover_exclusions, restore_bundle
from .database import connect, migrate
from .imports import import_collection, import_gallery
from .ingest import handle, ingest_page, queue


def main():
    cli=argparse.ArgumentParser(description="Private archive management")
    commands=cli.add_subparsers(dest="command",required=True)
    for name in ("import-json","import-gallery","import-collection","backup","restore"):
        cmd=commands.add_parser(name)
        cmd.add_argument("path",type=Path)
        if name=="restore":
            cmd.add_argument("--journal",type=Path,required=True)
        if name=="import-collection":
            cmd.add_argument("--enrich",action="store_true")
    search=commands.add_parser("backfill")
    search.add_argument("handle")
    search.add_argument("since",type=date.fromisoformat)
    search.add_argument("until",type=date.fromisoformat)
    args=cli.parse_args()
    migrate()
    recover_exclusions()
    with connect() as db:
        if args.command=="import-json":
            result=ingest_page(db,json.loads(args.path.read_text()))
        elif args.command=="import-gallery":
            result=import_gallery(db,args.path)
        elif args.command=="import-collection":
            result=import_collection(db,args.path,args.enrich)
        elif args.command=="backup":
            result=export_bundle(db,args.path)
        elif args.command=="restore":
            result=restore_bundle(db,args.path,args.journal)
        else:
            if args.since>=args.until:
                cli.error("until must be after since")
            target=handle(args.handle.lstrip("@"))
            key=f"{target}:{args.since}:{args.until}"
            window=[int(datetime.combine(d,time.min,timezone.utc).timestamp()) for d in (args.since,args.until)]
            queue(db,"window",key,{"handle":target,"window":window,"source":"twitterapi","scope":"window:"+key})
            result={"queuedWindow":key}
    print(json.dumps(result,ensure_ascii=False))


if __name__=="__main__":
    main()

