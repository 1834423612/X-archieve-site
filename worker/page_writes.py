"""Reserve slots at the shared writer fence only for background page writes."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from threading import BoundedSemaphore

# A small pipeline keeps the database writer busy while allowing an edit
# or a new claim through before an entire wave of finished HTTP requests.
# Exclusion and lease ownership are still enforced by PostgreSQL.
_slots = BoundedSemaphore(4)
_active = ContextVar("page_writer", default=None)


@dataclass
class _Window:
    db: object
    held: bool = False


@contextmanager
def page(db):
    """One background page. Nested ingestion can take the same fence again."""
    if _active.get() is not None:
        yield
        return
    token = _active.set(_Window(db))
    try:
        yield
    finally:
        release(db)
        _active.reset(token)


def before_guard(db):
    window = _active.get()
    if window is not None and window.db is db and not window.held:
        _slots.acquire()
        window.held = True


def release(db):
    """Also drop the slot before the HTTP read following an identity checkpoint."""
    window = _active.get()
    if window is not None and window.db is db and window.held:
        window.held = False
        _slots.release()
