"""Public read routes shared by request admission, scheduler and dashboard."""

from urllib.parse import urlsplit

POOL = "fxembed_pool"
ROUTES = frozenset(("profile", "status", "conversation", "statuses", "replies", "media", "articles"))


def route_for(endpoint, params):
    parts = urlsplit(endpoint).path.strip("/").split("/")
    if parts[0] == "2":
        parts = parts[1:]
    if len(parts) == 2 and parts[0] in ("profile", "status", "conversation", "thread"):
        return parts[0]
    if len(parts) == 3 and parts[0] == "profile" and parts[2] in ("statuses", "media", "articles"):
        if parts[2] == "statuses" and params.get("with_replies") == "true":
            return "replies"
        return parts[2]
    return None


def keys(route):
    # Never persist an arbitrary response header as a provider key.
    if route not in ROUTES:
        return ()
    return (f"{POOL}:{route}", f"{POOL}:pace:{route}")


# These fragments only receive static SQL expressions. The subplan is small,
# independent of job count, and sees both the hard and the pacing deadline.
def admitted(route, *, wall=False):
    clock = "clock_timestamp()" if wall else "now()"
    return f"""({route}) NOT IN (
        SELECT split_part(provider, ':', -1) FROM provider_cooldowns
        WHERE starts_with(provider, 'fxembed_pool:') AND retry_at>{clock})"""


OPERATION = """CASE WHEN subject.stage='profile' THEN 'profile'
    WHEN subject.stage='status' THEN CASE
        WHEN jobs.payload->'capturePolicy'->'comments'='false'::jsonb THEN 'status'
        ELSE 'conversation' END
    ELSE subject.route END"""
CLAIM = admitted(OPERATION) + f" AND ({OPERATION}) NOT IN (SELECT route FROM recovery_slots WHERE slots<=0)"


def ticket(alias, *, wall=False):
    return admitted(f"""CASE WHEN {alias}.job_type='status' THEN 'conversation'
        ELSE {alias}.payload->'pool'->>'route' END""", wall=wall)
