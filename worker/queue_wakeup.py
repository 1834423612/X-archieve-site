"""Wake this process's public queue after a submission commits.

The database is authoritative. Timed polling still covers other processes and
changes that did not come through the local API.
"""

import math
import threading
from contextlib import contextmanager
from time import monotonic

_changed = threading.Condition()
_deadlines = {}
_generation = 0
_fresh = False
_batch_size = 0
_claim_pending = False
_pool_turn = True
_ready = [0, 0]  # official and pool readers, excluding those doing network I/O


def notify(*, first_read=True, batch_size=1):
    global _generation, _fresh, _claim_pending, _batch_size
    with _changed:
        _generation += 1
        if first_read:
            _batch_size = (_batch_size if _fresh else 0) + batch_size
        if first_read and not _fresh:
            # Coalesce submissions until one reader exhausts the wave. A
            # refill of background comments must not cap the pool at one.
            _fresh = True
            _claim_pending = True
        _changed.notify_all()


def timer_turn(route, cold):
    """Rotate individual timers too. Never wait for a busy or disabled reader."""
    global _pool_turn
    with _changed:
        if not _ready[1]:
            return None
        if cold:
            return route
        first = route if _pool_turn else "official"
        _pool_turn = not _pool_turn
        return first


def claim_first():
    """Give a committed batch one turn ahead of maintenance, across readers."""
    global _claim_pending
    with _changed:
        pending = _claim_pending and _fresh
        _claim_pending = False
        return pending


def generation():
    with _changed:
        return _generation


def _reader(lane):
    return "source" if lane in ("source", "archive", "all") else lane


def after(lane, delay):
    """One local hint per 50 ms window. Never a lease, job id or DB timer.

    An idle reader will consume all elapsed hints for its source. Its next
    claim still verifies access, quotas and the exact deadline in PostgreSQL.
    Longer waits use the regular cross-process poll. No Timer threads.
    """
    if not 0 <= delay <= 10:
        return
    with _changed:
        now = monotonic()
        due = math.ceil((now + delay) * 20) / 20
        slots = _deadlines.setdefault(_reader(lane), set())
        if len(slots) >= 205:
            # An absent reader must not leave an unbounded process queue.
            slots.difference_update([t for t in slots if t < now - 0.25])
        slots.add(due)


def wait(previous, stopped, timeout, *, lane=None):
    """Return True to bypass only this reader's cached miss after a due page."""
    deadline = monotonic() + timeout
    with _changed:
        while _generation == previous and not stopped.is_set():
            now = monotonic()
            until = deadline
            slots = _deadlines.get(_reader(lane))
            if slots:
                earliest = min(slots)
                if earliest <= now:
                    slots.difference_update([t for t in slots if t <= now])
                    return True
                until = min(until, earliest)
            if until <= now:
                break
            # Short poll covers a new hint and shutdown without broadcasting
            # every page to all idle readers.
            _changed.wait(min(0.25, until - now))
    return False


@contextmanager
def available(lane):
    """Count idle and claiming readers, never hold the condition across SQL."""
    pool = lane == "pool"
    with _changed:
        _ready[pool] += 1
        previous = _generation
    try:
        yield previous
    finally:
        with _changed:
            _ready[pool] -= 1


def sharing():
    """Serialize same-source claims only for small submissions with two readers."""
    with _changed:
        return _fresh and _batch_size < 4 and all(_ready)


def direct_capacity(workers):
    """Both lanes lend spare slots only while the other reader is ready."""
    with _changed:
        if not _fresh or not all(_ready):
            return workers
        return min(workers, max(1, (_batch_size + 1) // 2))


def pool_capacity(workers):
    """Share a fresh wave, not a single connection, between idle providers."""
    with _changed:
        if not _fresh or not all(_ready):
            return workers
        # Always leave a newly submitted pair to two independent readers.
        # For a burst, amortize the ownership lock over a bounded batch.
        return min(workers, max(2, (workers + 1) // 2), max(1, _batch_size // 2))


def exhausted(previous):
    """One side ran out of eligible new work. Resume full independent batches."""
    global _fresh
    with _changed:
        if previous == _generation:
            _fresh = False
