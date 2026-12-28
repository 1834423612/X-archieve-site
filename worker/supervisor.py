"""Supervise the single local API/queue process without holding DB sessions."""

import fcntl
import logging
import os
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from http.client import HTTPConnection, HTTPException

PROBE_INTERVAL = 10
UNRESPONSIVE = 90
GRACE = 60
DRAIN = 900
RELOAD = 75
log = logging.getLogger(__name__)


class Lane(threading.Thread):
    """Track each queue separately, even when HTTP and other lanes work."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.progress()

    def progress(self):
        self.last_progress = time.monotonic()

    def stalled(self, resumed=None):
        if not self.is_alive():
            return False
        now = time.monotonic()
        # Wait at least a full lease under normal load. After a suspension,
        # give each loop time for a 60s renewal plus a DB checkout/reconnect.
        return now - self.last_progress > DRAIN or (
            resumed is not None and self.last_progress < resumed and now - resumed > UNRESPONSIVE
        )


def pulse():
    lane = threading.current_thread()
    if isinstance(lane, Lane):
        lane.progress()


@contextmanager
def ownership(path):
    """Retain ownership across restarts and until the last child exits."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = path.with_name(path.name + ".lock")
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("Archive backend already running for this socket") from None
        yield fd
    finally:
        os.close(fd)


def responsive(path):
    # Never send credentials, consult PostgreSQL, or queue work. A Basic auth
    # challenge is itself a response from the application's request handler.
    try:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(2)
            sock.connect(str(path))
            conn = HTTPConnection("localhost")
            conn.sock = sock
            conn.request("HEAD", "/api/health", headers={"Connection": "close"})
            with conn.getresponse() as result:
                return result.status in (200, 401)
    except (OSError, HTTPException):
        return False


def watch(child, path, stop):
    last_probe = failure = None
    # Schema migration and recovery on an existing archive can be slow.
    budget = DRAIN
    while not stop.wait(0.5):
        code = child.poll()
        if code is not None:
            return code
        now = time.monotonic()
        if last_probe is not None:
            if now - last_probe < PROBE_INTERVAL:
                continue
            # Some VMs advance the monotonic clock while suspended. Time
            # without a probe is not evidence of a wedged process.
            if now - last_probe > PROBE_INTERVAL * 3:
                failure = None
        last_probe = now
        if responsive(path):
            budget = UNRESPONSIVE
            failure = None
        elif failure is None:
            failure = now
        elif now - failure >= budget:
            log.warning("Archive backend unresponsive. Requesting graceful restart.")
            break
    child.terminate()
    try:
        return child.wait(timeout=DRAIN if stop.is_set() else GRACE)
    except subprocess.TimeoutExpired:
        log.error("Archive backend did not drain. Stopping stalled process.")
        child.kill()
        return child.wait()


def run(path, stop):
    delay = 1
    with ownership(path) as fd:
        while not stop.is_set():
            started = time.monotonic()
            child = subprocess.Popen(
                [sys.executable, "-m", "worker.dev", "--serve", str(os.getpid())],
                pass_fds=(fd,),
            )
            code = watch(child, path, stop)
            if stop.is_set():
                return
            if code == RELOAD:
                delay = 1
                continue
            if time.monotonic() - started >= 60:
                delay = 1
            log.warning("Backend exited (%s). Restarting in %ds.", code, delay)
            stop.wait(delay)
            delay = min(delay * 2, 30)
