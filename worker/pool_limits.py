"""Public read routes shared by request admission, scheduler and dashboard."""

from .source_registry import OPERATIONS as ROUTES
from .source_registry import POOL, operation
from .source_schedule import TICKET_GRACE

route_for = operation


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


def handoff_ready(alias):
    """Only soft failures let another reader ignore the primary's backoff."""
    return f"""({alias}.last_error_code ~ '^http_5[0-9]{{2}}$'
        OR {alias}.last_error_code IN ('route_cooling','http_408','ReadTimeoutError','TimeoutError','ConnectTimeoutError',
            'ConnectionResetError','ConnectionError','NewConnectionError','NameResolutionError',
            'ProtocolError','URLError'))"""


def valid_ticket(saved):
    """Use the same p1 envelope for claiming and reserving the next page.

    Both arguments passed here and to ticket_due are static SQL fragments.
    PostgreSQL caps regexp repetition bounds at 255, so bound size separately.
    """
    return f"""(jsonb_typeof({saved}->'next')='string'
          AND length({saved}->>'next') BETWEEN 51 AND 6003
          AND {saved}->>'next' COLLATE "C" ~ '^p1[.][A-Za-z0-9_-]+$')"""


def ticket_due(alias):
    return f"""CASE WHEN {alias}.payload->'pool'->>'retryAt' ~ '^[0-9]{{1,12}}([.][0-9]{{1,9}})?$'
              THEN ({alias}.payload->'pool'->>'retryAt')::numeric END"""


def ticket(alias, *, wall=False):
    """Affinity only. A paced route is still unavailable in CLAIM."""
    clock = "clock_timestamp()" if wall else "now()"
    return f"""(CASE WHEN {alias}.job_type='status' THEN 'conversation'
        ELSE {alias}.payload->'pool'->>'route' END) NOT IN (
        SELECT split_part(provider, ':', -1) FROM provider_cooldowns
        WHERE starts_with(provider,'fxembed_pool:') AND retry_at>{clock}
          AND (NOT starts_with(provider,'fxembed_pool:pace:')
               OR retry_at>{clock}+interval '{TICKET_GRACE} seconds'))"""
