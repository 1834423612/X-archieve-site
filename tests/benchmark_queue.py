"""PostgreSQL queue stress test, isolated fixtures only. Run scripts/test --queue."""

import json
import os
import re
import socket
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from math import ceil
from threading import Barrier, Event
from time import perf_counter
from unittest.mock import patch

from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

from worker import database, jobs, source_registry


def check(test, message):
    if not test:
        raise RuntimeError(message)


def open_db():
    # Reject before opening any connection, then also check the real endpoint.
    params = conninfo_to_dict(database.dsn())
    check(not (set(params) - {"host", "port", "user", "dbname"})
          and os.getenv("ARCHIVE_STORAGE") == "local"
          and params.get("host") == str(database.ROOT / ".runtime/socket")
          and params.get("port") == "55432" and params.get("user") == "archive"
          and re.fullmatch("xarchive_test_[0-9]+_[0-9]+", params.get("dbname", ""))
          and not any(os.getenv(k) for k in ("PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE")),
          "Only for scripts/test --queue")
    db = database.connect()
    if not (re.fullmatch("xarchive_test_[0-9]+_[0-9]+", db.info.dbname)
            and db.info.host == str(database.ROOT / ".runtime/socket")
            and db.info.port == 55432 and os.getenv("ARCHIVE_STORAGE") == "local"):
        db.close()
        raise RuntimeError("Only for a fresh local scripts/test database")
    db.execute("SET statement_timeout='12s'")
    db.execute("SET idle_in_transaction_session_timeout='20s'")
    db.commit()
    return db


def timed(reader):
    start = perf_counter()
    result = reader()
    return result, round((perf_counter() - start) * 1000, 2)


def report(label, times, **info):
    ordered = sorted(times)
    print(json.dumps(dict(scenario=label, n=len(times),
                          p50_ms=ordered[(len(times)-1)//2], p95_ms=ordered[ceil(len(times)*0.95)-1],
                          max_ms=ordered[-1], **info)), flush=True)


def seed(db, prefix, count, owners=None):
    db.execute("""INSERT INTO jobs (job_type,dedupe_key,payload)
        SELECT 'status', %s||i::text, jsonb_build_object('source','fxembed','scope',%s||i::text,
                    'id',(10000000+i)::text,'userId',(i %% %s + 1)::text)
        FROM generate_series(1,%s) i""", (prefix, prefix, owners or count, count))
    db.commit()


def finish(db):
    db.execute("""UPDATE jobs SET state='succeeded',lease_until=NULL,lease_owner=NULL
                  WHERE state IN ('ready','leased')""")
    db.commit()


def claim(db, lane="source", slots=None):
    with db.transaction():
        return jobs.claim(db, lane=lane, pool_slots=slots, shared_claim=True)


def check_plan(db, lane):
    """No serialized claim may classify the sixty thousand historical jobs."""
    class Explain:
        checked = False
        mutations = 0

        def execute(self, statement, params=()):
            rendered = statement if isinstance(statement, str) else statement.as_string(db)
            if "UPDATE jobs" in rendered:
                self.mutations += 1
            if "FROM candidate c WHERE" in rendered:
                plan = db.execute(sql.SQL("EXPLAIN (FORMAT JSON) ") + statement, params).fetchone()
                pending = [plan["QUERY PLAN"][0]["Plan"]]
                while pending:
                    node = pending.pop()
                    if node.get("Relation Name") == "jobs":
                        check(node["Node Type"] != "Seq Scan", f"{lane} scans completed jobs")
                    pending.extend(node.get("Plans", []))
                self.checked = True
            return db.execute(statement, params)

    wrapped = Explain()
    with db.transaction(force_rollback=True):
        jobs.claim(wrapped, lane=lane, shared_claim=True)
    check(wrapped.checked, "Missing job plan")
    check(wrapped.mutations == 1, f"Repeated cleanup and claim SQL in {lane}: {wrapped.mutations}")


def check_batch_locking(db):
    """A full batch skips locked rows and stops revisiting the queue once full."""
    seed(db, "skip-batch", 2000)
    seats = 8

    class Explain:
        rows = 0

        def execute(self, statement, params=()):
            rendered = statement if isinstance(statement, str) else statement.as_string(db)
            if "FROM candidate c WHERE" in rendered:
                # The mutation is rolled back before the functional probe.
                with db.transaction(force_rollback=True):
                    q = sql.SQL("EXPLAIN (ANALYZE, TIMING OFF, FORMAT JSON) ") + statement
                    tree = db.execute(q, params).fetchone()["QUERY PLAN"][0]["Plan"]
                    pending = [tree]
                    while pending:
                        node = pending.pop()
                        if node.get("Index Name") == "jobs_pkey":
                            self.rows += node["Actual Loops"]
                        pending.extend(node.get("Plans", []))
            return db.execute(statement, params)

    with open_db() as blocker, db.transaction():
        locked = blocker.execute("""SELECT job_id FROM jobs WHERE state='ready'
                     ORDER BY job_id LIMIT 3 FOR UPDATE""").fetchall()
        ids = {j["job_id"] for j in locked}
        wrapped = Explain()
        claimed = jobs.claim(wrapped, lane="pool", pool_slots=seats, shared_claim=True)
        check(len(claimed) == seats and ids.isdisjoint(j["job_id"] for j in claimed),
              "Blocked rows starved a batch")
        check(0 < wrapped.rows <= 4 * seats, f"Excessive batch primary key lookups: {wrapped.rows}")
        print(json.dumps({"scenario": "batch-locked-rows", "ready": 2000,
                          "leased": len(claimed), "skipped": len(ids), "key_lookups": wrapped.rows}))
    finish(db)


def simultaneous(label, workers, *, mixed=False, expect=None):
    gate = Barrier(workers, timeout=15)

    def try_once(slot):
        lane = "pool" if mixed and slot % 3 == 0 else "source"
        with open_db() as db:
            gate.wait()
            return timed(lambda: claim(db, lane))

    with ThreadPoolExecutor(max_workers=workers) as executor:
        results = list(executor.map(try_once, range(workers)))
    items = [job for job, _ in results if job]
    check(len({j["job_id"] for j in items}) == len(items), "Duplicate job")
    check(len({j["payload"]["userId"] for j in items}) == len(items), "Duplicate owner")
    check(len(items) == (workers if expect is None else expect), f"Lost slot in {label}: {len(items)}")
    report(label, [ms for _, ms in results], leased=len(items))


def quiet_service(db):
    """Model out-of-phase readers after a burst without sleeping between polls."""
    stop = Event()
    times = []
    with (patch.dict(os.environ, ARCHIVE_SOURCE_WORKERS="16"),
          patch.object(jobs, "_next_schedule", 0), patch.object(jobs, "_next_maintenance", float("inf")),
          patch.object(jobs, "_source_idle", None), patch.object(jobs, "monotonic") as clock,
          patch.object(jobs, "connect", side_effect=open_db) as checkout):
        for i in range(16 * 10):
            clock.return_value = 1000 + i * 3 / 16
            job, elapsed = timed(lambda: jobs._take_job("source", stop, False, True)[0])
            check(job is None, "Nonempty quiet lane")
            times.append(elapsed)
        scans = checkout.call_count
        report("quiet-service", times, seconds=30, checkouts=scans)
        seed(db, "awaken", 1)
        jobs.queue_wakeup.notify()
        check(jobs._take_job("source", stop, False, True)[0] is not None, "Missed idle submission")
        check(scans <= 13, f"Excess quiet scans: {scans}")
    finish(db)


def service_wave(count=24):
    """Same direct + pool worker entry points as production, without upstream I/O."""
    started = Barrier(count, timeout=15)
    stopped = Event()
    def once(n):
        lane = "pool" if n % 3 == 0 else "source"
        started.wait()
        return timed(lambda: jobs._take_job(lane, stopped, False, True)[0])

    with (patch.dict(os.environ, ARCHIVE_SOURCE_WORKERS="16", ARCHIVE_POOL_WORKERS="8"),
          patch.object(jobs, "_next_schedule", float("inf")),
          patch.object(jobs, "_pool_idle_until", 0), patch.object(jobs, "_source_idle", None),
          patch.object(jobs, "connect", side_effect=open_db) as checkout,
          ThreadPoolExecutor(count) as executor):
        results = list(executor.map(once, range(count)))
    rows = [row for row, _ in results if row]
    check(len({r["job_id"] for r in rows}) == count, "Repeated or empty service lease")
    check(len({r["payload"]["userId"] for r in rows}) == count, "Repeated service owner")
    check(sum(bool(r.get("_poolLease")) for r in rows) == count // 3, "Uneven service wave")
    report("service", [ms for _, ms in results], leased=len(rows), checkouts=checkout.call_count)


def consume(db, prefix, count, samples=4, slots=None):
    seed(db, prefix, count)
    times = []
    for _ in range(samples):
        result, elapsed = timed(lambda: claim(db, "pool" if slots else "source", slots))
        check(len(result) == slots if slots else bool(result), "Missing job")
        times.append(elapsed)
    report(prefix, times, ready=count, slots=slots or 1)
    finish(db)


def delayed_tickets(db, readers):
    """A backlog of aged, valid pool tickets with only media available elsewhere."""
    with db.transaction(force_rollback=True):
        db.execute("""INSERT INTO targets(handle,source,state,user_id)
            SELECT 'aged'||i::text,'fxembed','syncing',i::text FROM generate_series(1,2000) i""")
        db.execute("""INSERT INTO jobs(job_type,dedupe_key,payload)
            SELECT 'timeline',handle,jsonb_build_object(
              'source','fxembed','handle',handle,'userId',user_id,'anchorUserId',user_id,
              'recent',true,'pool',jsonb_build_object('uid',user_id,'paged',true,'route','replies',
                         'next','p1.'||repeat('a',64),'holdUntil',1))
            FROM targets WHERE handle LIKE 'aged%'""")
        db.execute("""INSERT INTO timeline_health(source,route,pagination,retry_at)
            SELECT unnest(%s::text[]),'replies',false,now()+interval '1 minute'""", (readers,))
        scan = sql.SQL("SELECT count(*) n FROM jobs WHERE state='ready' ") + jobs.pool_transfer.available()
        times = []
        for _ in range(5):
            count, elapsed = timed(lambda: db.execute(scan).fetchone()["n"])
            check(not count, "A weak reader superseded an active, valid next page")
            times.append(elapsed)
        report("aged-tickets", times, ready=2000, readers=len(readers))


def saturated_catalogue(db):
    """At the maximum directory size, only one compatible reader is ready."""
    entries = [{"id": f"peer{i}", "driver": "fxembed", "origin": f"https://peer{i}.example.org",
                "workers": 8} for i in range(64)]
    settings = source_registry.validate({"version": 1, "sources": entries})
    seed(db, "max-directory", 128)
    with patch.object(source_registry, "installed", return_value=settings), db.transaction(force_rollback=True):
        for lane in ("source", "pool"):
            check_plan(db, lane)
        readers = [node.provider for node in source_registry.direct()]
        last = readers[-1]
        db.execute("""INSERT INTO provider_cooldowns(provider,retry_at)
            SELECT unnest(%s::text[]), now()+interval '5 minutes'""", (readers,))
        idle, cold = timed(lambda: jobs.claim(db, lane="source", source_slots=8, shared_claim=True))
        check(not idle, "Cold reader leased work")
        db.execute("DELETE FROM provider_cooldowns WHERE provider=%s", (last,))
        picked, warm = timed(lambda: jobs.claim(db, lane="source", source_slots=8, shared_claim=True))
        check(len(picked) == len({job["job_id"] for job in picked}) == 8, "Lost a seat or assigned a duplicate")
        check(all(job["_provider"] == last and job["attempts"] == 1 for job in picked),
              "A blocked replica spent an attempt")
        report("all-cold", [cold], peers=64, leased=0)
        report("single-ready-peer", [warm], peers=64, leased=len(picked))
    finish(db)
    with patch.object(source_registry, "installed", return_value=settings):
        delayed_tickets(db, [node.series for node in source_registry.direct()])


def sweep_pressure(db):
    """A just-finished media head must not read every historical account job."""
    db.execute("""INSERT INTO jobs (job_type,dedupe_key,state,payload,updated_at)
               SELECT 'timeline','archived-'||i,'succeeded',jsonb_build_object(
                     'source','fxembed','scope','archived-'||i,'handle','old'||i,
                     'profileRoute','media','anchorUserId',i::text),
                     CASE WHEN i>22000 THEN now() ELSE now()-interval '1 day' END
               FROM generate_series(1,24000) i""")
    db.execute("ANALYZE jobs")
    db.commit()
    times = []
    for i in range(20):
        with db.transaction(force_rollback=True):
            payload = {"handle": "sweep", "source": "fxembed", "anchorUserId": "99999",
                       "profileRoute": "media", "scope": f"example-{i}"}
            _, elapsed = timed(lambda payload=payload: jobs.schedule_sweeps(db, {"job_id": 0}, payload))
            times.append(elapsed)
            check(db.execute("SELECT count(*) n FROM jobs WHERE state='ready'").fetchone()["n"] == 2,
                  "Independent routes not scheduled")
    report("sweep-lookup", times, timelines=24000, recent=2000)


def timer_pressure(db):
    """Hundreds of owners becoming eligible together after a quiet period."""
    db.execute("""INSERT INTO targets(handle,source,state,next_sync)
                  SELECT 'tm'||lpad(i::text,3,'0'),'fxembed','ready',now()
                  FROM generate_series(1,384) i""")
    db.commit()
    times = []
    calls = []

    def tick():
        timers = []
        with db.transaction(), db.pipeline(), patch.object(db, "execute", wraps=db.execute) as queries:
            jobs.schedule(db, maintenance=False, timers=timers)
            calls.append(queries.call_count)
        check(len(timers) == 32, "Missed timer wave")

    # Contention on one owner must not affect any others. Roll back this
    # trial, then check that the same batch can be scheduled from scratch.
    with open_db() as blocker, db.transaction(force_rollback=True):
        blocker.execute("SELECT handle FROM targets WHERE handle='tm001' FOR UPDATE")
        tick()
        first = db.execute("""SELECT payload->>'handle' AS handle FROM jobs
                               WHERE job_type='timeline' AND state='ready' ORDER BY job_id""").fetchall()
        check([r["handle"] for r in first] == [f"tm{i:03d}" for i in range(2, 34)], "Locked owner not skipped")
    calls.clear()
    for _ in range(12):
        times.append(timed(tick)[1])
    rows = db.execute("""SELECT payload->>'handle' AS handle FROM jobs
                          WHERE job_type='timeline' AND state='ready' ORDER BY job_id""").fetchall()
    check([r["handle"] for r in rows] == [f"tm{i:03d}" for i in range(1, 385)], "Missing or reordered timer")
    check(db.execute("SELECT count(*) n FROM targets WHERE state='syncing' AND handle LIKE 'tm%'").fetchone()["n"] == 384,
          "Timer did not start")
    report("timer-wave", times, owners=384, batch=32, queries_per_tick=max(calls))
    finish(db)


def run():
    with ExitStack() as stack:
        db = stack.enter_context(open_db())
        check(not db.execute("SELECT FROM site_users LIMIT 1").fetchone()
              and not db.execute("SELECT FROM jobs LIMIT 1").fetchone(), "Nonempty database")
        stack.enter_context(patch.object(socket, "getaddrinfo", side_effect=AssertionError("External DNS")))
        stack.enter_context(patch.object(jobs.pool_client, "enabled", return_value=True))
        stack.enter_context(patch.dict(os.environ, FXEMBED_SECONDARY_ORIGIN="", FXEMBED_MIRROR_ENABLED="1"))
        db.execute("""INSERT INTO jobs (job_type,dedupe_key,state,payload)
            SELECT 'status','done-'||i::text,'succeeded',jsonb_build_object(
                     'source','fxembed','scope','old-'||i::text,'id',i::text,'userId',(i%1000+1)::text)
            FROM generate_series(1,60000) i""")
        db.execute("ANALYZE jobs")
        db.commit()
        for lane in ("source", "pool"):
            report("idle-" + lane, [timed(lambda lane=lane: claim(db, lane))[1] for _ in range(10)], completed=60000)
        quiet_service(db)
        seed(db, "lone", 1)
        simultaneous("single", 8, mixed=True, expect=1)
        finish(db)
        consume(db, "steady", 48, samples=10)
        consume(db, "batch", 96, slots=8)
        seed(db, "burst", 256)
        simultaneous("mixed", 24, mixed=True)
        finish(db)
        for i in range(3):
            seed(db, f"service-{i}-", 256)
            service_wave()
            finish(db)
        seed(db, "same", 96, owners=3)
        simultaneous("three-owners", 16, mixed=True, expect=3)
        finish(db)
        check_batch_locking(db)
        consume(db, "surge", 2000)
        consume(db, "surge-batch", 2000, slots=8)
        settings = source_registry.validate({"version": 1, "sources": [
            {"id": f"test{i}", "driver": "fxembed", "origin": f"https://test{i}.example.org"}
            for i in range(8)
        ]})
        with patch.object(source_registry, "installed", return_value=settings):
            for lane in ("source", "pool"):
                check_plan(db, lane)
            consume(db, "custom-eight", 256)
            consume(db, "custom-surge", 2000)
        saturated_catalogue(db)

        # An uncommitted worker vanishes, then a committed worker dies. The
        # stale token must never overwrite the next claimant's progress.
        seed(db, "crash", 1)
        with ExitStack() as crash:
            vanished = open_db()
            crash.callback(vanished.close)
            orphan = jobs.claim(vanished, lane="source", shared_claim=True)
        stale = claim(db)
        check(stale["job_id"] == orphan["job_id"], "Lost rollback")
        db.execute("UPDATE jobs SET lease_until=now()-interval '1 minute' WHERE job_id=%s", (stale["job_id"],))
        db.commit()
        new = claim(db)
        check(new["lease_token"] > stale["lease_token"], "Stale lease")
        try:
            with db.transaction():
                jobs.release(db, stale, "succeeded")
        except jobs.LostLease:
            pass
        else:
            raise RuntimeError("Stale result committed")
        jobs.release(db, new, "succeeded")
        db.commit()
        seed(db, "locked", 2)
        with open_db() as blocker:
            locked = blocker.execute("""SELECT job_id FROM jobs WHERE state='ready'
                        ORDER BY job_id LIMIT 1 FOR UPDATE""").fetchone()
            chosen, elapsed = timed(lambda: claim(db))
            check(chosen and chosen["job_id"] != locked["job_id"], "Blocked on a busy row")
        check(claim(db)["job_id"] == locked["job_id"], "Lost locked work")
        finish(db)
        check(not db.execute("SELECT FROM jobs WHERE state<>'succeeded' LIMIT 1").fetchone(), "Run unfinished")
        report("rollback-expiry-skip-locked", [elapsed])
        sweep_pressure(db)
        timer_pressure(db)


if __name__ == "__main__":
    run()
