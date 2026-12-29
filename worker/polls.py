"""Archive the result we observed, independently of the post body hash.

Poll totals are mutable, like view counts. Keep the provider observations in
source_records and a compact projection on the corresponding post version.
Image slots share the regular download, visibility and deletion lifecycle.
"""

import math
import re
from datetime import datetime, timedelta, timezone

from psycopg.types.json import Jsonb

from .evidence import SENSITIVE


def _count(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,16}", value):
        value = int(value)
    if type(value) is int and 0 <= value <= 9007199254740991:
        return value


def _image(value):
    from .media import validated_url

    if isinstance(value, dict):
        value = value.get("url") or value.get("media_url_https")
    if not isinstance(value, str) or not 1 <= len(value) <= 4096 or re.search(r"[\s\\\x00-\x1f]", value):
        return None
    try:
        parts = validated_url(value)
    except ValueError:
        return None
    if parts.hostname == "pbs.twimg.com" and parts.path.strip("/") and not SENSITIVE.search(parts.query):
        return value


def _card(card):
    if not isinstance(card, dict):
        return {}
    if isinstance(card.get("legacy"), dict):
        card = card["legacy"]
    values = card.get("binding_values") or card.get("bindingValues")
    if isinstance(values, list):
        values = {v["key"]: v.get("value") for v in values if isinstance(v, dict) and isinstance(v.get("key"), str)}
    if not isinstance(values, dict):
        return {}

    def read(key):
        value = values.get(key)
        if isinstance(value, dict):
            for field in ("string_value", "boolean_value", "image_value"):
                if field in value:
                    return value[field]
        return value

    choices = []
    for n in range(1, 5):
        prefix = f"choice{n}_"
        if prefix + "label" not in values:
            break
        image = next((url for key in ("image_original", "image", "image_url", "image_large", "image_small")
                      if (url := _image(read(prefix + key)))), None)
        choices.append({"label": read(prefix + "label"), "count": read(prefix + "count"), "image_url": image})
    return {"choices": choices, "counts_are_final": read("counts_are_final"), "ends_at": read("end_datetime_utc")}


def normalize(value, card=None):
    raw = _card(card)
    if not isinstance(value, dict):
        value = raw
    rows = value.get("choices") or value.get("options")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 4:
        return None
    available = value.get("counts_available") is not False
    choices = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            return None
        label = row.get("label")
        if not isinstance(label, str) or not label.strip() or len(label) > 1024 or "\x00" in label:
            return None
        votes = _count(row.get("votes", row.get("count"))) if available else None
        pct = row.get("percentage") if available else None
        if type(pct) not in (float, int) or not 0 <= pct <= 100 or not math.isfinite(pct):
            pct = None
        choice = {"label": label, "votes": votes, "percentage": pct}
        image = _image(row.get("image_url") or row.get("image") or row.get("imageUrl"))
        if not image and len(raw.get("choices", [])) == len(rows):
            bound = raw["choices"][index]
            if bound["label"] == label:
                image = bound.get("image_url")
        if image:
            choice["imageUrl"] = image
        choices.append(choice)
    if len(choices) == 1:
        # Older providers keyed choices by label, collapsing identical labels.
        # No reliable totals or percentages can be inferred from one survivor.
        choices[0].update(votes=None, percentage=None)
        return {"choices": choices, "totalVotes": None, "endsAt": None, "final": None, "incomplete": True}
    total = _count(value.get("totalVotes", value.get("total_votes"))) if available else None
    if all(c["votes"] is not None for c in choices):
        total = _count(sum(c["votes"] for c in choices))
    if total is not None:
        for choice in choices:
            if choice["votes"] is not None:
                choice["percentage"] = choice["votes"] * 100 / total if total else 0
    end = value.get("endsAt") or value.get("ends_at") or value.get("end_datetime") or raw.get("ends_at")
    ends_at = None
    if isinstance(end, str) and len(end) <= 64:
        try:
            parsed = datetime.fromisoformat(end)
            if parsed.tzinfo is not None:
                ends_at = parsed.astimezone(timezone.utc).isoformat()
        except (ValueError, OverflowError):
            pass
    final = value.get("final", value.get("counts_are_final", raw.get("counts_are_final")))
    if type(final) is not bool:
        state = value.get("voting_status")
        remaining = value.get("time_left_en")
        if state in ("open", "closed"):
            final = state == "closed"
        elif isinstance(remaining, str) and remaining.strip():
            final = remaining.strip().casefold() == "final results"
        else:
            final = None
    if final and total is None:
        final = None
    return {"choices": choices, "totalVotes": total, "endsAt": ends_at, "final": final}


def merge(old, new):
    if not old or not new:
        return new or old
    if old.get("incomplete") or new.get("incomplete"):
        return old if new.get("incomplete") else new
    # A delayed timeline or a card with hidden results must never downgrade
    # a final snapshot. An alternative source can still supply missing images.
    prefer_old = ((old["final"] and not new["final"])
                  or (old["totalVotes"] is not None and new["totalVotes"] is None)
                  or (not new["final"] and (new["totalVotes"] or 0) < (old["totalVotes"] or 0)))
    primary, other = (old, new) if prefer_old else (new, old)
    if [c["label"] for c in old["choices"]] != [c["label"] for c in new["choices"]]:
        return old
    result = dict(primary, endsAt=primary["endsAt"] or other["endsAt"], choices=[])
    for current, prior in zip(primary["choices"], other["choices"]):
        choice = dict(current)
        if prior.get("imageUrl") and not current.get("imageUrl"):
            choice["imageUrl"] = prior["imageUrl"]
        result["choices"].append(choice)
    return result


def save(db, pid, rid, poll, *, content_hash=None):
    # No additional queries for ordinary posts. Repeated captures of one
    # poll update counts without re-enqueuing images that are already stored.
    db.execute(
        """WITH updated AS (
            UPDATE post_versions v SET rich_text=coalesce(v.rich_text,'{}') || jsonb_build_object('poll',%s::jsonb)
            FROM posts p WHERE v.post_id=%s AND p.post_id=v.post_id
              AND CASE WHEN %s::text IS NULL THEN v.version_id=p.selected_version_id
                       ELSE v.content_sha256=%s END
              AND v.rich_text->'poll' IS DISTINCT FROM %s::jsonb
            RETURNING v.version_id, v.rich_text->'poll' AS poll
        ), slots AS (
            INSERT INTO media_slots(post_version_id,slot_index,role,media_kind)
            SELECT version_id,n-1,'card_image','image' FROM updated,
                jsonb_array_elements(poll->'choices') WITH ORDINALITY AS x(c,n)
            WHERE c->>'imageUrl' IS NOT NULL
            ON CONFLICT(post_version_id,role,slot_index) WHERE post_version_id IS NOT NULL DO NOTHING
            RETURNING slot_id,slot_index
        ), variants AS (
            INSERT INTO media_variants(slot_id,variant_key,response_id,source_url,source_url_observed_at,state)
            SELECT slot_id,'playback',%s,poll->'choices'->slot_index->>'imageUrl',now(),'queued'
            FROM slots,updated RETURNING variant_id
        )
        INSERT INTO jobs(job_type,dedupe_key,payload,media_variant_id)
        SELECT 'download',variant_id::text,%s,variant_id FROM variants""",
        (Jsonb(poll), pid, content_hash, content_hash, Jsonb(poll), rid, Jsonb({"post":pid})),
    )


def recover(db, ids):
    """Repair existing selected snapshots without replaying timelines or author updates."""
    from .ingest import guard

    guard(db)
    seen = {}
    for row in db.execute(
        """SELECT s.post_id, s.response_id, s.body->'poll' AS poll
        FROM source_records s JOIN posts p USING(post_id)
        JOIN post_versions v ON p.selected_version_id=v.version_id
        WHERE s.post_id=ANY(%s) AND s.body->'poll'->'choices' IS NOT NULL
          AND s.body->>'id'=p.post_id AND s.body#>>'{author,id}'=p.author_user_id
          AND NOT p.is_stub AND NOT EXISTS (SELECT FROM exclusions e WHERE e.post_id=p.post_id)
          AND v.rich_text->'poll' IS NULL
        ORDER BY s.response_id,s.ordinal""", (ids,),
    ):
        candidate = normalize(row["poll"])
        if candidate:
            pid = row["post_id"]
            seen[pid] = (row["response_id"], merge(seen[pid][1] if pid in seen else None, candidate))
    for pid, (rid, poll) in seen.items():
        save(db, pid, rid, poll)
        if not poll["final"] and not poll.get("incomplete"):
            schedule(db, pid)
    return len(seen)


# An authorized public observation is required. Check the current owner and
# availability again before the request and under the writer lock on return.
_ELIGIBLE = """
    SELECT p.post_id,p.author_user_id,v.rich_text->'poll' AS poll,
           (v.rich_text#>>'{poll,endsAt}')::timestamptz AS deadline
    FROM posts p JOIN post_versions v ON v.version_id=p.selected_version_id
    WHERE p.post_id=%s AND p.author_user_id IS NOT NULL AND p.availability='available'
      AND v.rich_text->'poll' IS NOT NULL
      AND v.rich_text#>>'{poll,final}' IS DISTINCT FROM 'true'
      AND v.rich_text#>>'{poll,incomplete}' IS DISTINCT FROM 'true'
      AND NOT public_post_locked(p.post_id,p.author_user_id)
      AND NOT EXISTS (SELECT FROM exclusions e WHERE e.post_id=p.post_id)
      AND NOT EXISTS (SELECT FROM remote_posts r WHERE r.post_id=p.post_id AND r.resolved_at IS NULL)
      AND NOT EXISTS (SELECT FROM remote_accounts a WHERE a.user_id=p.author_user_id AND a.resolved_at IS NULL)
      AND NOT EXISTS (SELECT FROM targets t WHERE t.user_id=p.author_user_id AND t.state='paused')
      AND EXISTS (SELECT FROM source_records s JOIN raw_responses r USING(response_id)
                  WHERE s.post_id=p.post_id AND s.provider='fxembed' AND r.endpoint_name<>'fxembed-session'
                    AND s.body->>'id'=p.post_id AND s.body#>>'{author,id}'=p.author_user_id
                    AND (s.body ? 'poll' OR s.body ? 'card'))
"""


def schedule(db, pid):
    # One durable timer per post. Revisits cannot reset the retry budget or
    # push the deadline out. An explicit final result cancels pending work.
    db.execute(
        """WITH eligible AS (""" + _ELIGIBLE + """), cancel AS (
           DELETE FROM jobs WHERE job_type='poll_refresh' AND dedupe_key=%s
           AND state='ready' AND NOT EXISTS (SELECT FROM eligible))
        INSERT INTO jobs(job_type,dedupe_key,payload,priority,run_after,max_attempts)
        SELECT 'poll_refresh',post_id,jsonb_build_object(
                   'source','fxembed','id',post_id,'userId',author_user_id,'deadline',deadline),
               65, CASE WHEN deadline IS NULL THEN now()+interval '10 minutes'
                        WHEN deadline>now()+interval '2 hours' THEN now()+(deadline-now())/2
                        ELSE greatest(now(),deadline) END,10
        FROM eligible
        ON CONFLICT(job_type,dedupe_key) DO UPDATE
          SET run_after=least(jobs.run_after,excluded.run_after),payload=excluded.payload
          WHERE jobs.state='ready' AND jobs.payload->>'deadline' IS DISTINCT FROM excluded.payload->>'deadline'
          AND excluded.payload->>'deadline' IS NOT NULL""", (pid, pid),
    )


_UNKNOWN_END = (600, 3600, 21600, 86400, 604800)
_AFTER_END = (60, 300, 1800, 7200)


def _next_check(job, now, deadline):
    if job["attempts"] >= job["max_attempts"]:
        return None
    if deadline:
        if deadline > now:
            return deadline
        base = max(deadline, job["created_at"])
        return next((base + timedelta(seconds=s) for s in _AFTER_END
                     if base + timedelta(seconds=s) > now), None)
    if job["attempts"] < len(_UNKNOWN_END):
        return max(now + timedelta(minutes=1),
                   job["created_at"] + timedelta(seconds=_UNKNOWN_END[job["attempts"]]))


def _finish(db, job, *, pending=False, wait=0):
    from .jobs import release

    if pending:
        row = db.execute(_ELIGIBLE, (job["dedupe_key"],)).fetchone()
        now = db.execute("SELECT clock_timestamp() AS stamp").fetchone()["stamp"]
        if row and (due := _next_check(job, now, row["deadline"])):
            db.execute("""UPDATE jobs SET state='ready',lease_owner=NULL,lease_until=NULL,
                       run_after=greatest(%s,clock_timestamp()+make_interval(secs=>%s)),updated_at=now()
                       WHERE job_id=%s""", (due, wait, job["job_id"]))
            return
    release(db, job, "succeeded")


def failed(db, job, exc):
    from .source_policy import access_refused
    from .sources import can_try_alternative

    status = getattr(exc, "status", None)
    reason = getattr(exc, "code", None)
    retry = (status not in (401, 403, 404, 410) and not access_refused(reason)
             and reason not in ("status_unavailable", "post_deleted", "root_author_mismatch")
             and (can_try_alternative(exc) or status == 429 or (status and 500 <= status < 600)))
    _finish(db, job, pending=retry, wait=getattr(exc, "retry_after", None) or 0)


def refresh(db, job):
    """Fetch a single public post. Never recrawl replies or change the timeline."""
    from . import sources
    from .ingest import guard, ingest_page
    from .jobs import fence

    pid = job["dedupe_key"]
    uid = job["payload"]["userId"]
    with db.transaction():
        fence(db, job, lock=False)
        before = db.execute(_ELIGIBLE, (pid,)).fetchone()
        if not before or before["author_user_id"] != uid:
            return _finish(db, job)
    item = sources.single_public_status(pid)[0]
    guard(db)
    fence(db, job)
    row = db.execute(_ELIGIBLE, (pid,)).fetchone()
    evidence = item.get("_evidence") or {}
    if (not row or row["author_user_id"] != uid or item.get("id") != pid
            or (item.get("author") or {}).get("id") != uid
            or (evidence.get("author") or {}).get("protected")
            or evidence.get("protected")):
        return _finish(db, job)
    poll = item.get("poll")
    if poll and not poll.get("incomplete") and merge(row["poll"], poll) != row["poll"]:
        update = {"id": pid, "author": {"id": uid}, "_pollUpdate": True,
                  "poll": poll, "_evidence": {"id": pid, "author": {"id": uid}, "poll": evidence.get("poll", poll)}}
        ingest_page(db, {"posts": [update]}, "fxembed", endpoint="fxembed-v2-status",
                    preserve_snapshots=True, restore_profiles_separately=True)
    _finish(db, job, pending=True)
