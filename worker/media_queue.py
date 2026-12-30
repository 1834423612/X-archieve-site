"""Worker counts and admission control for one archive."""

import os
from contextlib import contextmanager
from threading import BoundedSemaphore, Lock
from time import monotonic

# Stage requests don't need a database connection. Only allow this many
# simultaneous claims/publications, even when the Worker window is larger.
MAX_MEDIA_SESSIONS = 18
MAX_POOL_WORKERS = 12
media_sessions = BoundedSemaphore(MAX_MEDIA_SESSIONS)


def source_workers():
    return max(1, min(28, int(os.getenv("ARCHIVE_SOURCE_WORKERS", "1"))))


def pool_workers():
    return max(1, min(MAX_POOL_WORKERS, int(os.getenv("ARCHIVE_POOL_WORKERS", "2"))))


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
