"""Local Waitress and archive workers sharing one reloadable process."""

import errno
import os
import signal
import socket
import stat
import sys
import threading
import time
from contextlib import contextmanager, suppress
from pathlib import Path

from waitress import create_server, wasyncore

from . import jobs, private_runs
from .api import app
from .backup import recover_exclusions
from .database import ROOT, migrate, service_connections


def snapshot(root):
    stamps = {}
    for pattern in ("worker/*.py", "db/*.sql", ".state/fx-pool/enabled"):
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


def serve(path, shutdown, *, root=ROOT):
    original = snapshot(root)
    stopped = threading.Event()
    workers = []
    channels = {}
    reloading = False
    with listener(path) as sock:
        migrate()
        recover_exclusions()
        server = create_server(app, sockets=[sock], map=channels, clear_untrusted_proxy_headers=False)
        try:
            # A dedicated serial lane persists per-account approvals across
            # browser disconnects and drains a single page on code reload.
            personal = threading.Thread(
                target=private_runs.loop, args=(stopped,), name="fx-manual"
            )
            personal.start()
            workers.append(personal)
            for lane in jobs.queue_lanes():
                worker = threading.Thread(target=jobs.run_queue, args=(lane, stopped), name=lane)
                worker.start()
                workers.append(worker)
            check_at = time.monotonic()
            while True:
                if shutdown.is_set():
                    stopped.set()
                elif not stopped.is_set() and time.monotonic() >= check_at:
                    check_at = time.monotonic() + 0.5
                    if snapshot(root) != original:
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


def main():
    path = Path(os.environ.get("ARCHIVE_API_SOCKET", ""))
    if not path.is_absolute():
        raise SystemExit("ARCHIVE_API_SOCKET must be an absolute Unix socket path")
    shutdown = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: shutdown.set())
    with service_connections():
        reload_requested = serve(path, shutdown)
    if reload_requested:
        os.execv(sys.executable, [sys.executable, "-m", "worker.dev"])


if __name__ == "__main__":
    main()
