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
_ready = [0, 0]  # official and pool readers, excluding those doing network I/O


def notify():
    global _generation, _fresh
    with _changed:
        _generation += 1
        _fresh = True
        _changed.notify_all()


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
    with _changed:
        return _fresh and all(_ready)


def exhausted(previous):
    """One side ran out of eligible new work. Resume full independent batches."""
    global _fresh
    with _changed:
        if previous == _generation:
            _fresh = False
