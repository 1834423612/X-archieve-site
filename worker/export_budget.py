"""Shared UTC reservations for building offline ZIPs in the private R2 bucket.

This ledger counts this application's *packing* traffic only. A failed, cancelled
or ambiguous operation never earns a refund or an automatic second attempt.
"""

import os
from dataclasses import dataclass
from time import monotonic

from .database import connect

# Config can only lower these ceilings, even for admin regenerations.
MAX_BYTES = 10 * 1024**3
MAX_CALLS = 2500
DAY_CALLS = 400
MAX_WRITES = 5000
MAX_READS = 20000


class PackError(ValueError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Usage:
    bytes: int
    calls: int
    writes: int
    reads: int


@dataclass(frozen=True)
class Ticket:
    deadline: float

    def check(self):
        if monotonic() >= self.deadline:
            raise PackError("export_reset")


def limit(suffix, maximum):
    raw = os.getenv("ARCHIVE_EXPORT_" + suffix, str(maximum))
    if not raw.isascii() or not raw.isdigit() or len(raw) > 16:
        raise PackError("export_config")
    return min(int(raw), maximum)


def reserve(usage):
    """One short committed transaction per build, no lock over any R2 I/O."""
    if (
        any(type(x) is not int or x < 0 for x in vars(usage).values())
        or not usage.bytes
    ):
        raise PackError("export_config")
    with connect() as db:
        db.execute("SET LOCAL lock_timeout='3s'")
        db.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended('xarchive:export-budget',0))"
        )
        now = monotonic()
        row = db.execute(
            """WITH t AS MATERIALIZED (SELECT clock_timestamp() AT TIME ZONE 'UTC' AS stamp)
               SELECT stamp::date AS day,
                      extract(epoch FROM date_trunc('day',stamp) + interval '1 day' - stamp) AS left,
                      coalesce(sum(u.calls) FILTER (WHERE day=stamp::date),0) AS today,
                      coalesce(sum(u.calls),0) AS calls,coalesce(sum(u.bytes),0) AS bytes,
                      coalesce(sum(u.writes),0) AS writes,coalesce(sum(u.reads),0) AS reads
                 FROM t LEFT JOIN reading_export_usage u
                 ON u.day BETWEEN date_trunc('month',stamp)::date AND stamp::date GROUP BY stamp"""
        ).fetchone()
        for field, maximum, total in (
            ("MONTH_BYTES", MAX_BYTES, row["bytes"] + usage.bytes),
            ("MONTH_CALLS", MAX_CALLS, row["calls"] + usage.calls),
            ("DAY_CALLS", DAY_CALLS, row["today"] + usage.calls),
            ("MONTH_WRITES", MAX_WRITES, row["writes"] + usage.writes),
            ("MONTH_READS", MAX_READS, row["reads"] + usage.reads),
        ):
            if total > limit(field, maximum):
                raise PackError(
                    "export_daily_calls"
                    if field == "DAY_CALLS"
                    else "export_" + field.lower()
                )
        # Stop a long build at the boundary instead of spending tomorrow's
        # allowance from yesterday's reservation.
        ticket = Ticket(now + float(row["left"]) - 1)
        ticket.check()
        db.execute(
            """INSERT INTO reading_export_usage AS u(day,bytes,calls,writes,reads) VALUES (%s,%s,%s,%s,%s)
               ON CONFLICT(day) DO UPDATE SET bytes=u.bytes+excluded.bytes,calls=u.calls+excluded.calls,
                   writes=u.writes+excluded.writes,reads=u.reads+excluded.reads""",
            (row["day"], usage.bytes, usage.calls, usage.writes, usage.reads),
        )
    return ticket
