"""Run via scripts/test --readers against a fresh Unix-socket test database."""

import logging
import os
import secrets
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote

import urllib3
from PIL import Image
from waitress import create_server

from worker import api, database, ingest, site_auth
from worker.media import publish_file


def run():
    os.environ["ARCHIVE_REQUIRE_LOGIN"] = "1"
    logging.getLogger("waitress").setLevel(logging.ERROR)
    with database.connect() as db:
        if not (
            db.info.dbname.startswith("xarchive_test_")
            and db.info.host == str(database.ROOT / ".runtime/socket")
            and os.environ.get("ARCHIVE_STORAGE") == "local"
            and not db.execute("SELECT FROM site_users LIMIT 1").fetchone()
        ):
            raise RuntimeError("Only for a fresh local test database")
        users = []
        with db.cursor() as c:
            c.execute(
                "insert into site_users(username,password_hash) select 'localuser'||n,'local' from generate_series(1,300) n returning id"
            )
            users = [(r["id"], secrets.token_urlsafe(32)) for r in c.fetchall()]
            c.executemany(
                "insert into site_sessions(token_hash,user_id,expires_at) values(%s,%s,now()+interval '1 hour')",
                [(site_auth._digest(token), uid) for uid, token in users],
            )
            c.execute(
                "insert into site_links(owner_id,kind,target,x_uid) select id,'handle','test'||n,n::text from site_users cross join generate_series(1,6)n"
            )
        ingest.ingest_page(
            db,
            {
                "posts": [
                    {
                        "id": str(1000 + i),
                        "text": "test " + str(i),
                        "media": [
                            {
                                "kind": "image",
                                "url": "https://pbs.twimg.com/media/test.png",
                            }
                        ]
                        if i == 0
                        else [],
                        "author": {
                            "id": str(1 + i % 9),
                            "handle": "test" + str(1 + i % 9),
                        },
                        "createdAt": f"2025-01-01T01:{i // 60:02d}:{i % 60:02d}Z",
                    }
                    for i in range(900)
                ]
            },
        )
        with TemporaryDirectory() as folder:
            vid = db.execute(
                "SELECT variant_id FROM media_variants LIMIT 1"
            ).fetchone()["variant_id"]
            path = Path(folder) / "local.png"
            Image.new("RGB", (128, 128)).save(path)
            reference = path.read_bytes()[:32]
            publish_file(db, vid, path)
        db.execute("ANALYZE site_links")
        db.execute("ANALYZE timeline_events")
        db.execute("ANALYZE posts")
    with database.service_connections() as pool:
        channels = {}
        server = create_server(
            api.app,
            host="127.0.0.1",
            port=0,
            threads=8,
            connection_limit=512,
            asyncore_use_poll=True,
            map=channels,
        )
        worker = threading.Thread(target=server.run, daemon=True)
        worker.start()
        base = "http://127.0.0.1:" + str(server.effective_port)
        http = urllib3.PoolManager(maxsize=300)

        def request(n, path):
            uid, token = users[n % 300]
            write = path.endswith("/marks")
            media = path.startswith("/media/")
            headers = {
                "Cookie": "xarchive_session=" + token,
                "X-Archive-User": str(uid),
                "Content-Type": "application/json",
            }
            if media:
                headers.update(Range="bytes=0-31")
            started = time.monotonic()
            res = http.request(
                "PUT" if write else "GET",
                base + "/api" + path,
                headers=headers,
                body=b'{"liked":true}' if write else None,
                timeout=30,
                retries=False,
            )
            elapsed = round((time.monotonic() - started) * 1000)
            if media:
                if res.status != 206 or res.data != reference:
                    raise RuntimeError("Invalid media response")
                data = None
            else:
                if res.status != 200:
                    raise RuntimeError(f"HTTP {res.status} at {path.split('?')[0]}")
                data = res.json()
                if write and not data["liked"]:
                    raise RuntimeError("Write not acknowledged")
                if path.startswith("/feed") and (
                    len(data["posts"]) != 40
                    or any(int(p["author"]["id"]) > 6 for p in data["posts"])
                ):
                    raise RuntimeError("Wrong timeline or unauthorized author")
            return (
                "write" if write else path.split("/")[1].split("?")[0],
                elapsed,
                data,
            )

        def session(n):
            # All accounts read a page, follow its own cursor and fetch an image
            # range. Interleave writes, author directories and post detail.
            metrics = []

            def visit(path):
                kind, elapsed, data = request(n, path)
                metrics.append((kind, elapsed))
                return data

            pid = 1000 + (n % 100) * 9 + n % 6
            paths = [
                "/posts/" + str(pid),
                "/accounts?limit=5",
                "/posts/" + str(pid) + "/marks",
            ]
            if n % 2:
                visit(paths[n % 3])
            feed = "/feed?kind=original" + ("&owner=" + str(1 + n % 6) if n % 4 else "")
            page = visit(feed)
            visit("/media/" + str(vid))
            if not n % 2:
                visit(paths[n % 3])
            visit(feed + "&includeTotal=0&cursor=" + quote(page["nextCursor"], safe=""))
            return metrics

        try:
            start = time.monotonic()
            with ThreadPoolExecutor(max_workers=300) as ex:
                results = [
                    metric for group in ex.map(session, range(300)) for metric in group
                ]
            print(
                "300 accounts, seconds",
                round(time.monotonic() - start, 2),
                Counter(x[0] for x in results),
            )
            for k in ["all", "feed", "posts", "accounts", "media", "write"]:
                lat = sorted(x[1] for x in results if x[0] == k or k == "all")
                print(
                    k,
                    len(lat),
                    "p50/p95/max ms",
                    lat[len(lat) // 2],
                    lat[int(0.95 * len(lat))],
                    lat[-1],
                )
            with database.connect() as db:
                count = db.execute(
                    "select count(distinct owner_id) n from site_marks where liked"
                ).fetchone()["n"]
                if count != 100:
                    raise RuntimeError(f"Expected 100 saved marks, found {count}")
                print("Verified 100 separate mark owners")
            print(pool.get_stats())
        finally:
            http.clear()
            server.task_dispatcher.shutdown()
            server.close()
            worker.join(3)


if __name__ == "__main__":
    run()
