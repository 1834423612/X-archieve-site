"""Wake this process's public queue after a submission commits.

The database is authoritative. Timed polling still covers other processes and
changes that did not come through the local API.
"""

import threading
from contextlib import contextmanager
from time import monotonic

_changed = threading.Condition()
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


def wait(previous, stopped, timeout):
    """A commit between the empty scan and this wait must not be missed."""
    deadline = monotonic() + timeout
    with _changed:
        while _generation == previous and not stopped.is_set():
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            # Prompt shutdown even when the supervisor only sets stopped.
            _changed.wait(min(0.25, remaining))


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
