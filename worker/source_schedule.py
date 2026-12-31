"""Shared scheduling rules. A page quantum affects fairness, never admission."""

import os

# A healthy next-page ticket may ask for brief pacing. Keep the walk
# together for at most one idle poll. Never soften an upstream cooldown.
TICKET_GRACE = 3


def page_interval():
    return max(1, int(os.getenv("ARCHIVE_PAGE_INTERVAL", "6")))


def quantum():
    return max(1, int(os.getenv("ARCHIVE_PAGES_PER_RUN", "25")))


def yield_turn(pages, budget=None):
    return pages > 0 and pages % (budget or quantum()) == 0


def ticket_turn(saved, now, budget=None):
    """Keep issuer affinity across a yield. Never manufacture a provider wait."""
    saved["holdUntil"] = now + 90
    if yield_turn(saved["pages"], budget):
        saved["yielded"] = True
