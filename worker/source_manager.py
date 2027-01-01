"""One admission/dispatch path for all account readers, including local sessions.

A gate owns capacity, never credentials, targets, response bodies or cursors.
Grants, durable quotas and wire-format validation stay with their adapters.
"""

import ipaddress
import socket
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from time import monotonic
from urllib.parse import urlsplit

import urllib3

from . import source_registry as registry


class SourceError(ValueError):
    def __init__(self, message, code="source_unavailable", *, retryable=False, issue=None):
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.issue = issue


_selected = ContextVar("configured_public_reader", default=None)


def provider_for(job, exc):
    """Name the actual request even after its per-job context has unwound."""
    if getattr(exc, "provider", None):
        return exc.provider
    owner = job.get("lease_owner") or ""
    if job.get("_poolLease") or owner.startswith("pool-"):
        return registry.POOL
    if job.get("_mirrorLease") or owner.startswith("mirror-"):
        return registry.MIRROR
    return job.get("_provider") or job.get("payload", {}).get("source")


def primary():
    return _selected.get() or registry.source("official")


@contextmanager
def select(provider):
    """A scheduler chooses a public identity. Never bind a job URL or any secret."""
    node = None
    if provider and provider.startswith(registry.NODE):
        node = next((n for n in registry.peers() if n.provider == provider), None)
        if not node:
            raise SourceError("Public reader disabled", "source_disabled")
    token = _selected.set(node)
    try:
        yield
    finally:
        _selected.reset(token)


class Busy(TimeoutError):
    """No upstream attempt has taken place."""

    def __init__(self, provider):
        super().__init__("Source capacity in use")
        self.provider = provider


@dataclass
class _Route:
    limit: int
    active: int = 0
    failures: int = 0
    successes: int = 0
    last: float = 0
    duration: float = 0

    def observe(self, ok, elapsed, ceiling):
        # No credit for refusals, local deferrals, cancellation or target misses.
        if ok is None:
            return
        if ok:
            self.duration = elapsed if not self.duration else 0.8 * self.duration + 0.2 * elapsed
            self.failures = 0
            self.successes += 1
            if self.successes >= max(4, self.limit):
                self.limit = min(ceiling, self.limit + 1)
                self.successes = 0
        else:
            self.successes = 0
            self.failures += 1
            if self.failures % 3 == 0:
                self.limit = max(1, (self.limit + 1) // 2)


class _Gate:
    def __init__(self):
        self.lock = threading.Condition()
        self.active = 0
        self.routes = {}

    def route(self, operation, ceiling):
        if operation not in self.routes:
            self.routes[operation] = _Route(ceiling)
        return self.routes[operation]


_lock = threading.Lock()
_gates = {}
_local = threading.local()
ADMISSION_TIMEOUT = 12.0


def admission_remaining():
    """Share the local queueing budget with the host pacer, including nested callbacks."""
    until = getattr(_local, "deadline", None)
    return ADMISSION_TIMEOUT if until is None else max(0.0, until - monotonic())


def _gate(node, ceiling):
    # The catalogue is immutable during a process lifetime. An origin change
    # can never inherit an old origin's incidents or share a credential.
    key = node.id, node.origin, ceiling
    with _lock:
        if key not in _gates:
            _gates[key] = _Gate()
        return _gates[key]


def snapshot(node, operation):
    if operation not in node.operations:
        raise SourceError("Unsupported operation", "source_disabled")
    capacity = node.limits()[0]
    gate = _gate(node, capacity)
    with gate.lock:
        route = gate.route(operation, capacity)
        return {"capacity": capacity, "active": gate.active, "limit": route.limit,
                "inFlight": route.active, "failures": route.failures,
                "last": route.last, "duration": route.duration}


def score(node, operation):
    info = snapshot(node, operation)
    saturated = info["active"] >= info["capacity"] or info["inFlight"] >= info["limit"]
    load = max(info["active"] / info["capacity"], info["inFlight"] / info["limit"])
    # Give recently failing routes a quiet probe window, never a hard local
    # outage. With no other node the work can still proceed at lower capacity.
    failure = min(4, info["failures"])
    recovering = failure > 0 and monotonic() - info["last"] < 2 ** failure
    return saturated, recovering, load * (1 + min(info["duration"], 10) / 10), info["last"]


def room(node, operation):
    """Free seats for a wave of unpinned heads, rechecked at request time."""
    state = snapshot(node, operation)
    return max(0, min(state["capacity"] - state["active"], state["limit"] - state["inFlight"]))


def ranked(nodes, operation, *, preserve_ties=False):
    """Score admitted candidates only. Caller order can rotate ties for explicit reads."""
    choices = [(n, score(n, operation)) for n in nodes if n.permits(operation)]
    choices.sort(key=lambda item: item[1][:3] if preserve_ties else item[1])
    return choices


def choose(nodes, operation):
    """Choose among equivalent, already authorized, unpinned work only."""
    choices = ranked(nodes, operation)
    return choices[0][0] if choices else None


def _outcome(status):
    if isinstance(status, str) and len(status) == 3 and status.isascii() and status.isdecimal():
        status = int(status)
    if status in (408, 425, 429) or isinstance(status, int) and 500 <= status < 600:
        return False
    return True if status in (200, 204) else None


def run(node, operation, send, *, scope, timeout=None):
    """Acquire per-node and route capacity together, without holding either lock over I/O."""
    if node.scope != scope or not node.permits(operation):
        raise SourceError("Source does not permit this operation", "source_disabled")
    current = getattr(_local, "node", None)
    if current is not None:
        # Re-entrant official callbacks must still check pacing and cooldown.
        if current.id == node.id == "official":
            return send()
        raise SourceError("Nested source request", "pool_scope")
    deadline = monotonic() + (ADMISSION_TIMEOUT if timeout is None else timeout)
    ceiling = node.limits()[0]
    gate = _gate(node, ceiling)
    with gate.lock:
        route = gate.route(operation, ceiling)
        if not gate.lock.wait_for(
            lambda: gate.active < ceiling and route.active < route.limit, timeout=max(0, deadline - monotonic())
        ):
            raise Busy(node.provider)
        gate.active += 1
        route.active += 1
        started = route.last = monotonic()
    ok = None
    _local.node = node
    _local.deadline = deadline
    try:
        result = send()
        ok = _outcome(result.get("code", 200)) if isinstance(result, dict) else True
        return result
    except Busy:
        # A local host lock timeout is a TimeoutError but never an upstream sample.
        raise
    except (OSError, urllib3.exceptions.HTTPError):
        ok = False
        raise
    except Exception as exc:
        ok = _outcome(getattr(exc, "status", None))
        raise
    finally:
        _local.node = _local.deadline = None
        with gate.lock:
            gate.active -= 1
            route.active -= 1
            route.observe(ok, monotonic() - started, ceiling)
            gate.lock.notify_all()


class _PublicConnection(urllib3.connection.HTTPSConnection):
    """Pin DNS answers for configured domains while retaining the TLS/HTTP hostname."""

    def _new_conn(self):
        hostname = self._dns_host
        if "https://" + hostname in registry.FIXED_ORIGINS:
            return super()._new_conn()
        try:
            records = socket.getaddrinfo(hostname, self.port, type=socket.SOCK_STREAM)
            addresses = list(dict.fromkeys(ipaddress.ip_address(item[4][0]) for item in records))
        except socket.gaierror as exc:
            raise urllib3.exceptions.NameResolutionError(hostname, self, exc) from exc
        # Check the whole set, including IPv4 transition addresses. Resolve
        # once per connection, never pass the domain for a second resolution.
        if not addresses or any(not _public(ip) for ip in addresses):
            raise SourceError("Public source resolved to an unsafe address", "profile_origin_invalid")
        # Prefer the resolver's first address and at most one alternate,
        # choosing the other family when possible. This only retries TCP
        # establishment, before TLS or any HTTP bytes, on a shared deadline.
        first = addresses[0]
        alternate = next((ip for ip in addresses if ip.version != first.version),
                         addresses[1] if len(addresses) > 1 else None)
        timeout = self.timeout
        deadline = monotonic() + (timeout if isinstance(timeout, (float, int)) else 10)
        try:
            self._dns_host = str(first)
            if alternate is not None:
                self.timeout = max(0.001, (deadline - monotonic()) / 2)
            try:
                return super()._new_conn()
            except urllib3.exceptions.ConnectTimeoutError:
                remaining = deadline - monotonic()
                if alternate is None or remaining <= 0:
                    raise
                self._dns_host = str(alternate)
                self.timeout = remaining
                return super()._new_conn()
        finally:
            # Restore the original name before SNI and certificate checks.
            self._dns_host, self.timeout = hostname, timeout


def _public(ip):
    if not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_loopback:
        return False
    if ip.version == 6:
        return (not ip.ipv4_mapped and not ip.sixtofour and not ip.teredo
                and not ip.is_site_local and not ip.scope_id
                and ip not in ipaddress.ip_network("64:ff9b::/96"))
    return True


class _PublicPool(urllib3.HTTPSConnectionPool):
    ConnectionCls = _PublicConnection


def http_client():
    manager = urllib3.PoolManager(timeout=urllib3.Timeout(connect=10, read=35))
    # Never mutate urllib3's process-wide pool mapping, used by other adapters.
    manager.pool_classes_by_scheme = {"https": _PublicPool}
    return manager


def read_body(response, limit, started):
    """Cap decoded bytes and elapsed time between chunks, including short reads.

    A socket timeout alone can be reset by one byte. read1 returns available
    data instead of waiting to fill a large read. Single-read transports may
    not expose that method. Closing the response remains the caller's job.
    """
    incremental = callable(getattr(type(response), "read1", None))
    body = bytearray()
    while len(body) < limit:
        if monotonic() - started >= 75:
            raise TimeoutError("Source response deadline exceeded")
        chunk = response.read1(min(65536, limit - len(body))) if incremental else response.read(limit)
        if monotonic() - started >= 75:
            raise TimeoutError("Source response deadline exceeded")
        if not incremental:
            return chunk
        if not chunk:
            break
        body.extend(chunk)
    return bytes(body)


def read_http(endpoint, params, headers, send):
    """Resolve an exact origin *and* operation before inspecting any transport."""
    path = urlsplit(endpoint)
    origin = "https://" + path.netloc
    if (not endpoint.startswith(origin + "/") or path.query or path.fragment
            or path.scheme != "https" or endpoint != origin + path.path):
        raise SourceError("Invalid source endpoint", "profile_origin_invalid")
    operation = registry.operation(endpoint, params)
    allowed = set()
    scope = "public"
    if origin == registry.OFFICIAL_ORIGIN:
        node = registry.source("official")
    elif origin == registry.POOL_ORIGIN:
        node = registry.source("pool")
        allowed = {"authorization", "cf-access-client-id", "cf-access-client-secret"}
    elif origin == registry.PAID_ORIGIN:
        node = registry.source("twitterapi")
        scope = "paid"
        allowed = {"x-api-key"}
        operation = {"/twitter/user/info": "profile", "/twitter/tweets": "status",
                     "/twitter/user/last_tweets": "statuses", "/twitter/tweet/advanced_search": "window"}.get(path.path)
    else:
        node = registry.by_origin(origin) or next(
            (n for n in registry.mirrors(operation, fallback=True) if n.origin == origin), None
        )
        if node is None:
            raise SourceError("Unregistered public origin", "profile_origin_invalid")
    if not operation or any(key.lower() not in allowed for key in headers):
        raise SourceError("Invalid source request", "pool_scope")
    return run(node, operation, send, scope=scope)


def admitted(endpoint):
    node = getattr(_local, "node", None)
    if node and node.origin and endpoint.startswith(node.origin + "/"):
        return node
    return None


def interval(endpoint):
    if node := admitted(endpoint):
        return node.interval()
    if endpoint.startswith(registry.POOL_ORIGIN + "/"):
        return registry.source("pool").interval()
    return None
