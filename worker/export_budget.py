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


def _snapshot(db):
    return db.execute(
        """WITH t AS MATERIALIZED (SELECT clock_timestamp() AT TIME ZONE 'UTC' AS stamp)
           SELECT stamp::date AS day,
                  extract(epoch FROM date_trunc('day',stamp) + interval '1 day' - stamp) AS left,
                  coalesce(sum(u.calls) FILTER (WHERE day=stamp::date),0) AS today,
                  coalesce(sum(u.calls),0) AS calls,coalesce(sum(u.bytes),0) AS bytes,
                  coalesce(sum(u.writes),0) AS writes,coalesce(sum(u.reads),0) AS reads
             FROM t LEFT JOIN reading_export_usage u
             ON u.day BETWEEN date_trunc('month',stamp)::date AND stamp::date GROUP BY stamp"""
    ).fetchone()


def report(db):
    """A small, read-only admin report. Do not take the reservation lock."""
    row = _snapshot(db)

    def counter(key, field, maximum):
        return {"used": int(row[key]), "limit": limit(field, maximum)}

    return {
        "day": row["day"].isoformat(),
        "monthBytes": counter("bytes", "MONTH_BYTES", MAX_BYTES),
        "dayCalls": counter("today", "DAY_CALLS", DAY_CALLS),
        "monthCalls": counter("calls", "MONTH_CALLS", MAX_CALLS),
        "monthWrites": counter("writes", "MONTH_WRITES", MAX_WRITES),
        "monthReads": counter("reads", "MONTH_READS", MAX_READS),
    }


def reserve(usage):
    """Reserve a standalone operation, e.g. an explicit operator probe."""
    with connect() as db:
        return _reserve(db, usage)


def reserve_job(db, job, usage):
    """Durably fence the lease and spend once before any R2 operation.

    A lost Commit or Complete acknowledgement must not initiate a second
    assembly. Recovery asks for a new, explicitly confirmed export instead.
    """
    with db.transaction():
        db.execute("SET LOCAL lock_timeout='3s'")
        claimed = db.execute(
            """UPDATE jobs j SET payload = j.payload || '{"exportReserved":true}'::jsonb
                 FROM reading_exports e WHERE j.job_id=%s AND j.job_type='reading_export'
                  AND j.state='leased' AND j.lease_token=%s AND j.lease_owner=%s
                  AND j.lease_until>clock_timestamp() AND NOT j.payload ? 'exportReserved'
                  AND e.job_id=j.job_id AND e.export_id=%s AND e.revoked_at IS NULL
                  AND e.cleaned_at IS NULL AND e.expires_at IS NULL RETURNING j.job_id""",
            (
                job["job_id"],
                job["lease_token"],
                job["lease_owner"],
                job["payload"]["exportId"],
            ),
        ).fetchone()
        if not claimed:
            raise PackError("export_interrupted")
        ticket = _reserve(db, usage)
    db.commit()
    return ticket


def _check_capacity(row, usage):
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


def preflight(db):
    """Reject a disabled or exhausted ledger before reading an author's history.

    Even a metadata-only archive needs a create, part, completion and HEAD.
    A concurrent admission or a larger estimate can still fail at reserve().
    """
    _check_capacity(_snapshot(db), Usage(bytes=1, calls=0, writes=3, reads=1))


def _reserve(db, usage):
    if (
        any(type(x) is not int or x < 0 for x in vars(usage).values())
        or not usage.bytes
    ):
        raise PackError("export_config")
    db.execute("SET LOCAL lock_timeout='3s'")
    db.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended('xarchive:export-budget',0))"
    )
    now = monotonic()
    row = _snapshot(db)
    _check_capacity(row, usage)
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


if __name__ == "__main__":
    import json

    with connect() as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        print(json.dumps(report(conn), indent=2))
