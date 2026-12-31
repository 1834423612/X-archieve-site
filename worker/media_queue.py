"""Worker counts and admission control for one archive."""

import json
import os
import stat
from contextlib import contextmanager
from functools import cache
from pathlib import Path
from threading import BoundedSemaphore, Lock
from time import monotonic
from typing import NamedTuple

from . import source_registry

# Stage requests don't need a database connection. Only allow this many
# simultaneous claims/publications, even when the Worker window is larger.
MAX_MEDIA_SESSIONS = 18
MAX_POOL_WORKERS = 32
CAPACITY = Path(__file__).resolve().parents[1] / ".state" / "fx-pool" / "capacity.json"


class PoolCeiling(NamedTuple):
    workers: int
    rpm: int
    accounts: int | None


@cache
def pool_ceiling():
    """Load only the local CLI's verified counts, once per process. Never contact the Worker here."""
    fallback = PoolCeiling(2, 200, None)
    try:
        if CAPACITY.parent.is_symlink() or CAPACITY.parent.parent.is_symlink():
            return fallback
        fd = os.open(CAPACITY, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > 1024:
                return fallback
            data = json.loads(f.read(1025))
        if not isinstance(data, dict) or set(data) != {"accounts", "maxInFlight", "totalLimit"}:
            return fallback
        if not all(type(v) is int and v > 0 for v in data.values()):
            return fallback
        count = data["accounts"]
        limits = data["maxInFlight"], data["totalLimit"]
        if limits in ((count*6, count*750), (count*3, count*250)):
            return PoolCeiling(*limits, count)
    except (OSError, ValueError, RecursionError):
        pass
    return fallback


def pool_capacity():
    """Report the same local snapshot as admission. Never read remote status on page views."""
    workers = os.getenv("ARCHIVE_POOL_WORKERS") == "auto"
    rpm = os.getenv("ARCHIVE_POOL_RPM") == "auto"
    if not (workers or rpm):
        return None
    ceiling = pool_ceiling()
    return {
        "accounts": ceiling.accounts,
        "workersAuto": workers,
        "rpmAuto": rpm,
        "capped": workers and ceiling.workers > MAX_POOL_WORKERS,
    }


def media_session_limit():
    # At most 65 simultaneous source/media checkouts. Reserve 7 for nested
    # provider checks and 12 for the UI, heartbeats and maintenance.
    return min(MAX_MEDIA_SESSIONS, 65 - (source_workers() + pool_workers() + 1))


@cache
def media_sessions():
    # Load .env before sizing this semaphore, just like the connection pool.
    return BoundedSemaphore(media_session_limit())


def source_workers():
    # All compatible hosts share the existing 28-thread / connection ceiling.
    return max(1, min(28, sum(s.limits()[0] for s in source_registry.direct())))


def pool_workers():
    return source_registry.source("pool").limits()[0]


def lane_count():
    edge = (
        os.getenv("ARCHIVE_STORAGE") == "r2"
        and os.getenv("ARCHIVE_MEDIA_WORKER_URL")
        and os.getenv("ARCHIVE_MEDIA_WORKER_TOKEN")
    )
    return max(0, min(40 if edge else 4, int(os.getenv("ARCHIVE_MEDIA_WORKERS", "0"))))


class DownloadWindow:
    """Limit outstanding leases before checking out a connection, never during a PUT."""

    def __init__(self, maximum):
        self.lock = Lock()
        self.maximum = maximum
        self.limit = min(4, maximum)
        self.active = 0
        self.retrying = 0
        self.resume = self.grow_after = 0

    def enter(self):
        with self.lock:
            if self.active >= self.limit or monotonic() < self.resume:
                return False
            self.active += 1
            return True

    def leave(self):
        with self.lock:
            self.active -= 1

    @contextmanager
    def retry_slot(self, workers):
        # Limit claims that could need a local download *before* leasing.
        # All other lanes can skip those jobs and still fetch fresh media.
        if not workers or self.maximum == 1:
            yield True
            return
        with self.lock:
            allowed = self.retrying < min(workers, self.maximum - 1)
            if allowed:
                self.retrying += 1
        try:
            yield allowed
        finally:
            if allowed:
                with self.lock:
                    self.retrying -= 1

    def recovery_started(self):
        with self.lock:
            if self.retrying and monotonic() >= self.grow_after:
                self.limit = max(self.limit, self.retrying + 1)

    def idle(self):
        # Keep one probe for new media even during a lengthy recovery.
        with self.lock:
            self.limit = self.retrying + 1
            self.resume = max(self.resume, monotonic() + 3)

    def completed(self):
        with self.lock:
            if monotonic() >= max(self.grow_after, self.resume):
                self.limit = min(self.maximum, self.limit + 1)

    def resource_limit(self):
        # 1102 is per invocation, unlike a provider-wide 429. Limit the burst
        # without repeatedly halving or pausing unrelated small transfers.
        with self.lock:
            self.limit = min(self.limit, 12)
            self.grow_after = max(self.grow_after, monotonic() + 10)

    def pressure(self, delay=0):
        # Errors from the same in-flight burst count as a single decrease.
        with self.lock:
            now = monotonic()
            if now >= self.grow_after:
                self.limit = max(1, self.limit // 2)
            self.resume = max(self.resume, now + max(1, delay))
            self.grow_after = self.resume + 10
