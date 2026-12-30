"""Cross-check a degraded public head without borrowing the other reader's cursor."""

from dataclasses import dataclass, field

import urllib3
from psycopg import sql

from . import (
    capture_plan,
    handoff,
    pool_client,
    provider_limit,
    reply_queue,
    route_health,
    sources,
)
from .ingest import ingest_page
from .media import UpstreamError


def prepare(db, job, payload, progress, uid):
    # A successful official head needs no extra SQL or network traffic. Delay
    # checking the live subject and cooldown until that route actually fails.
    if (
        not uid
        or payload.get("source") != "fxembed"
        or job.get("_poolLease")
        # A freshly resolved identity is eligible after checkpoint_identity()
        # commits it. Never start an extra network read under its write lock.
        or uid not in (job["payload"].get("anchorUserId"), job["payload"].get("userId"))
        or job.get("_mirrorLease")
        or progress.get("pages")
        or progress.get("cursor")
        or any(
            key in payload
            for key in (
                "privateUid",
                "mark",
                "loginRequired",
                "requiresLogin",
                "sourceRefused",
                "publicReview",
                "anchorPostId",
                "byHandle",
                "profileRoute",
                "recoveryRoute",
                "coverageReview",
                "reviewParked",
            )
        )
        or not (
            payload.get("pool") or pool_client.enabled() or sources.secondary_origin()
        )
    ):
        return None
    return Review(db, job["job_id"], uid, payload)


@dataclass
class Review:
    db: object
    job_id: int
    uid: str
    payload: dict
    evidence: dict = field(default_factory=dict)
    items: list = field(default_factory=list)
    supplement_only: bool = False

    def public(self):
        return (
            self.db.execute(
                sql.SQL("""SELECT FROM jobs WHERE job_id=%s AND job_type='timeline'
                AND state='leased' AND NOT starts_with(dedupe_key,'enrich:')
                AND public_job_owner(payload)=%s AND public_hold_until(payload) IS NULL
                AND {}""").format(handoff.PUBLIC_SUBJECT),
                (self.job_id, self.uid),
            ).fetchone()
            is not None
        )

    def available(self, source):
        # Match the scheduler's per-subject ten-minute lookback. This
        # includes a preceding manual check and a concurrent background run.
        provider = provider_limit.POOL if source == "pool" else provider_limit.MIRROR
        return (
            self.db.execute(
                """SELECT WHERE NOT EXISTS (SELECT FROM provider_cooldowns
                   WHERE provider=%s AND retry_at>now())
               AND NOT EXISTS (SELECT FROM jobs j JOIN queue_job_sources s USING(job_id)
                   WHERE j.job_type='timeline' AND j.payload->>'source'='fxembed'
                     AND j.updated_at>now()-interval '25 minutes'
                     AND j.payload->>'handle'=%s AND s.source=%s AND s.last_route='replies'
                     AND s.last_at>now()-interval '10 minutes')
               AND (%s OR NOT EXISTS (SELECT FROM public_mirror_progress
                   WHERE user_id=%s AND route='statuses' AND retry_at>now()))""",
                (provider, self.payload["handle"], source, source == "pool", self.uid),
            ).fetchone()
            is not None
        )

    def check(self, exc):
        if (
            getattr(exc, "pool_blocked", False)
            or getattr(exc, "retry_after", 0)
            or not (
                pool_client.available(exc, verify_missing=True)
                or isinstance(exc, route_health.Cooling)
                or getattr(exc, "empty_head", False)
            )
            or not self.public()
        ):
            return
        prior = self.payload.get("pool") or {}
        if (
            prior.get("uid", self.uid) == self.uid
            and prior.get("route", "replies") == "replies"
            and (prior.get("listing") or prior.get("paged"))
        ):
            self.evidence = {
                "source": "pool",
                "route": "replies",
                "added": prior.get("added", 0),
                "outcome": "verified" if prior.get("pages") else "inconclusive",
            }
            return
        if not prior and pool_client.enabled() and self.available("pool"):
            source = "pool"
        elif (
            not self.payload.get("mirror")
            and sources.secondary_origin()
            and self.available("mirror")
        ):
            source = "mirror"
        else:
            return
        try:
            if source == "pool":
                items = sources.review_pool_head(self.uid)
                if items is None:
                    return
            else:
                # A failed guest head must not call the pool a second time.
                with sources.pool_already_tried():
                    items, _ = sources.fetch_page(
                        "fxembed",
                        "timeline",
                        "id:" + self.uid,
                        None,
                        profile="replies",
                        secondary=True,
                    )
        except (provider_limit.Waiting, route_health.Cooling):
            return
        except (
            UpstreamError,
            sources.SourceError,
            OSError,
            urllib3.exceptions.HTTPError,
        ) as error:
            if (
                getattr(error, "retry_after", 0)
                or getattr(error, "pool_blocked", False)
                or getattr(error, "status", None) in (401, 402, 403, 429)
                or getattr(error, "code", None)
                in (
                    "profile_protected",
                    "profile_login_required",
                    "profile_restricted",
                    "pool_restricted",
                )
            ):
                raise
            outcome = "inconclusive"
        else:
            include = False
            for item in items:
                if not item.get("_context"):
                    include = (item.get("owner") or item.get("author") or {}).get(
                        "id"
                    ) == self.uid
                if include:
                    self.items.append(item)
            outcome = "verified" if self.items else "inconclusive" if items else "empty"
        self.evidence = {
            "source": source,
            "route": "replies",
            "added": 0,
            "outcome": outcome,
        }


def save(db, job, payload, review, policy, primary):
    """Called under the ordinary writer fence. Never replace a saved snapshot."""
    if not review.evidence or not review.public():
        return
    payload["coverageReview"] = review.evidence
    if review.evidence["source"] == "pool":
        payload.setdefault(
            "pool", {"listing": True, "uid": review.uid, "route": "replies"}
        )
    if not review.items:
        return
    selected = capture_plan.selected(review.items, policy)
    known = {item["id"] for item in primary}
    known.update(
        row["id"]
        for row in db.execute(
            """SELECT id FROM unnest(%s::text[]) ids(id)
           WHERE EXISTS (SELECT FROM posts WHERE post_id=id AND NOT is_stub)
              OR EXISTS (SELECT FROM exclusions WHERE post_id=id)
              OR EXISTS (SELECT FROM remote_posts WHERE post_id=id AND resolved_at IS NULL)
              OR public_post_locked(id,%s)""",
            ([item["id"] for item in selected], review.uid),
        )
    )
    fresh = []
    include = False
    for item in selected:
        if not item.get("_context"):
            include = item["id"] not in known
        if include and item["id"] not in known:
            fresh.append(item)
            known.add(item["id"])
    if fresh:
        ingest_page(
            db,
            {"posts": fresh},
            "fxembed",
            endpoint="fxembed-v2-profile-replies",
            profile_ids={review.uid},
        )
        if policy.get("comments", True):
            reply_queue.observe(db, job, review.uid, fresh)
        review.evidence["added"] = sum(not item.get("_context") for item in fresh)
