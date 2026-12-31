"""Local Waitress and archive workers sharing one reloadable process."""

import errno
import logging
import os
import re
import signal
import socket
import stat
import sys
import threading
import time
from contextlib import contextmanager, suppress
from pathlib import Path

from waitress import create_server, wasyncore

from . import jobs, private_runs, site_auth, supervisor
from .api import app
from .backup import recover_exclusions
from .database import ROOT, migrate, service_connections


def load_dev_ingest(root):
    """Refresh public limits from the dev file, retaining shell credentials."""
    keys = ("ARCHIVE_MEDIA_WORKER_URL", "ARCHIVE_MEDIA_WORKER_TOKEN")
    if os.getenv("ARCHIVE_PRODUCTION") == "1":
        return
    read_pair = not any(key in os.environ for key in keys)
    with suppress(FileNotFoundError):
        for line in (root / ".env").read_text().splitlines():
            rate = re.fullmatch(
                r"\s*(?:export\s+)?(ARCHIVE_(?:FXEMBED_RPM|POOL_RPM|SOURCE_WORKERS|POOL_WORKERS|POOL_ARTICLES|REPLY_QUEUE_LIMIT))="
                r"""(['"]?)(0|[1-9][0-9]{0,5}|auto)\2\s*""", line
            )
            if rate:
                if rate[3] == "auto" and rate[1] not in ("ARCHIVE_POOL_WORKERS", "ARCHIVE_POOL_RPM"):
                    continue
                if rate[1] == "ARCHIVE_REPLY_QUEUE_LIMIT" and os.getenv(rate[1]) == "0":
                    continue  # Respect an explicit process-level opt-out.
                os.environ[rate[1]] = rate[3]
                continue
            match = re.fullmatch(
                r"\s*(?:export\s+)?(ARCHIVE_MEDIA_WORKER_(?:URL|TOKEN)|FXEMBED_MIRROR_ENABLED|"
                r"ARCHIVE_EXPORT_(?:MODE|CHANNEL|DAY_CALLS|MONTH_(?:BYTES|CALLS|WRITES|READS)))=(.*)", line
            )
            if match:
                key, value = match.groups()
                if key in keys and not read_pair:
                    continue
                if len(value) >= 2 and value[0] in ("'", '"') and value[-1] == value[0]:
                    value = value[1:-1]
                os.environ.setdefault(key, value)


def snapshot(root):
    stamps = {}
    for pattern in ("worker/*.py", "db/*.sql", ".state/fx-pool/enabled", ".state/fx-pool/capacity.json", ".state/sources.json", ".env"):
        for file in root.glob(pattern):
            with suppress(FileNotFoundError):
                info = file.stat()
                stamps[file] = info.st_mtime_ns, info.st_size, info.st_ino
    return stamps


@contextmanager
def listener(path):
    """Pre-bind privately. Waitress's unix_socket option unlinks live sockets."""
    if not path.is_absolute():
        raise ValueError("An absolute socket path is required")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with suppress(FileNotFoundError):
        previous = path.lstat()
        if not stat.S_ISSOCK(previous.st_mode) or previous.st_uid != os.geteuid():
            raise FileExistsError(path)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(0.25)
            if probe.connect_ex(str(path)) != errno.ECONNREFUSED:
                raise FileExistsError(path)
        if not os.path.samestat(previous, path.lstat()):
            raise FileExistsError(path)
        path.unlink()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        # This runs before any worker or Waitress threads exist.
        mask = os.umask(0o177)
        try:
            sock.bind(str(path))
        finally:
            os.umask(mask)
        owned = path.lstat()
        try:
            sock.listen()
            yield sock
        finally:
            with suppress(FileNotFoundError):
                if os.path.samestat(owned, path.lstat()):
                    path.unlink()


def serve(path, shutdown, *, root=ROOT, parent=None):
    production = os.getenv("ARCHIVE_PRODUCTION") == "1"
    original = None if production else snapshot(root)
    stopped = threading.Event()
    workers = []
    channels = {}
    reloading = False
    stalled = set()
    with listener(path) as sock:
        migrate()
        if parent is not None and os.getenv("ARCHIVE_REQUIRE_LOGIN", "1") != "0":
            site_auth.prepare()
        recover_exclusions()
        def application(environ, start_response):
            failed = stopped.is_set() and not reloading and not shutdown.is_set()
            if environ.get("PATH_INFO") == "/api/health" and (stalled or failed):
                start_response("503 Service Unavailable", [
                    ("Content-Length", "0"), ("Cache-Control", "no-store"), ("Retry-After", "5"),
                ])
                return [b""]
            return app(environ, start_response)

        server = create_server(
            application, sockets=[sock], map=channels, clear_untrusted_proxy_headers=False,
            threads=8, connection_limit=512, asyncore_use_poll=True,
            url_scheme="https" if production else "http",
        )
        try:
            # A dedicated serial lane persists per-account approvals across
            # browser disconnects and drains a single page on code reload.
            personal = supervisor.Lane(
                target=private_runs.loop, args=(stopped,), name="fx-manual"
            )
            personal.start()
            workers.append(personal)
            for lane in jobs.queue_lanes():
                worker = supervisor.Lane(target=jobs.run_queue, args=(lane, stopped), name=lane)
                worker.start()
                workers.append(worker)
            check_at = time.monotonic()
            last_check = time.time()
            resumed = None
            while True:
                if parent is not None and os.getppid() != parent:
                    shutdown.set()
                if shutdown.is_set():
                    stopped.set()
                elif time.monotonic() >= check_at:
                    check_at = time.monotonic() + 0.5
                    wall = time.time()
                    if wall - last_check > 45:
                        resumed = time.monotonic()
                    last_check = wall
                    stale = {w for w in workers if w.stalled(resumed)}
                    for worker in stale - stalled:
                        logging.getLogger(__name__).warning("Archive queue stalled: %s", worker.name)
                    stalled = stale
                    if not all(worker.is_alive() for worker in workers):
                        stopped.set()
                    elif not stopped.is_set() and original is not None and snapshot(root) != original:
                        reloading = True
                        stopped.set()
                        print("Archive code changed. Draining active jobs before reload.", flush=True)
                if stopped.is_set() and not any(worker.is_alive() for worker in workers):
                    break
                # Continue serving readers while active leases finish and commit.
                wasyncore.loop(map=channels, timeout=0.2, count=1)
            if not shutdown.is_set() and not reloading:
                raise RuntimeError("Archive queue stopped unexpectedly")
        finally:
            stopped.set()
            for worker in workers:
                worker.join()
            server.accepting = False
            try:
                # Keep the I/O loop pumping pending responses, ignoring idle keep-alives.
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline and any(
                    ch.requests or ch.total_outbufs_len for ch in server.active_channels.values()
                ):
                    wasyncore.loop(map=channels, timeout=0.1, count=1)
            finally:
                wasyncore.close_all(map=channels)
                server.task_dispatcher.shutdown()
    return reloading and not shutdown.is_set()


def main(parent=None):
    path = Path(os.environ.get("ARCHIVE_API_SOCKET", ""))
    if not path.is_absolute():
        raise SystemExit("ARCHIVE_API_SOCKET must be an absolute Unix socket path")
    shutdown = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda *_: shutdown.set())
    if parent is None:
        return supervisor.run(path, shutdown)
    if os.getppid() != parent:
        return
    load_dev_ingest(ROOT)
    with service_connections():
        reload_requested = serve(path, shutdown, parent=parent)
    if reload_requested:
        return supervisor.RELOAD


if __name__ == "__main__":
    if len(sys.argv) == 1:
        sys.exit(main())
    if len(sys.argv) == 3 and sys.argv[1] == "--serve":
        sys.exit(main(int(sys.argv[2])))
    raise SystemExit("Use scripts/run to launch the archive backend")
