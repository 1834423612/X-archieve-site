"""Read-only source catalogue. Configuration can narrow a grant, never create one."""

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass, replace
from functools import cache
from pathlib import Path
from types import MappingProxyType
from urllib.parse import urlsplit

from . import source_schedule
from .source_policy import ROUTE_FAMILY

CONFIG = Path(__file__).resolve().parents[1] / ".state" / "sources.json"
OFFICIAL_ORIGIN = "https://api.fxtwitter.com"
POOL_ORIGIN = "https://fxtw-pool.kjch.net"
PAID_ORIGIN = "https://api.twitterapi.io"
OPERATIONS = frozenset(("profile", "status", "conversation", "statuses", "replies", "media", "articles"))
# Database/graph identities are logical services. Nodes are deployment configuration.
OFFICIAL = "fxembed"
MIRROR = "fxembed_mirror"
POOL = "fxembed_pool"
NODE = "fxembed_node:"
PUBLIC_LABELS = MappingProxyType({OFFICIAL: "official", MIRROR: "mirror", POOL: "pool"})
_MAX_BYTES = 64 * 1024


class ConfigError(ValueError):
    """Messages may contain schema names, never submitted values or free text."""


@dataclass(frozen=True, slots=True)
class Source:
    id: str
    driver: str
    provider: str
    origin: str | None
    scope: str = "public"
    operations: frozenset = OPERATIONS
    workers: int = 1
    rpm: int = 60
    hourly: int | None = None
    daily: int | None = None
    enabled: bool = True

    @property
    def peer(self):
        return self.provider.startswith(NODE)

    @property
    def issuer(self):
        return hashlib.sha256(f"{self.id}@{self.origin}".encode()).hexdigest()

    @property
    def series(self):
        # Public counters and probes must not expose an origin, account or
        # config id. A replacement host starts a new time series.
        return "node_" + self.issuer[:12] if self.peer else PUBLIC_LABELS[self.provider]

    def permits(self, route):
        """Credentials and target authorization are checked separately by the adapter."""
        return self.enabled and route in self.operations and not (
            self.provider == POOL and route == "articles" and os.getenv("ARCHIVE_POOL_ARTICLES") != "1"
        ) and not (
            (self.provider == MIRROR or self.peer) and os.getenv("FXEMBED_MIRROR_ENABLED", "1") != "1"
        )

    def limits(self):
        workers, rpm = self.workers, self.rpm
        if self.id == "pool":
            from .media_queue import pool_ceiling

            slots = os.getenv("ARCHIVE_POOL_WORKERS", "2")
            rate = os.getenv("ARCHIVE_POOL_RPM", "200")
            workers = min(workers, pool_ceiling().workers if slots == "auto" else max(1, int(slots)))
            value = pool_ceiling().rpm if rate == "auto" else (
                int(rate) if re.fullmatch(r"[1-9][0-9]{0,5}", rate) else 200
            )
            rpm = min(rpm, value)
        elif self.id == "official":
            workers = min(workers, max(1, int(os.getenv("ARCHIVE_SOURCE_WORKERS", "1"))))
            rate = os.getenv("ARCHIVE_FXEMBED_RPM", "")
            rpm = min(rpm, int(rate) if re.fullmatch(r"[0-9]{1,6}", rate) and int(rate)
                      else 60 / source_schedule.page_interval())
        elif self.id in ("mirror", "twitterapi"):
            interval = os.getenv("ARCHIVE_MIRROR_INTERVAL", str(source_schedule.page_interval()))
            rpm = min(rpm, 60 / max(1, int(interval)))
        return workers, rpm

    def interval(self):
        return 60 / self.limits()[1]


_BUILTINS = {
    "official": Source("official", "fxembed", OFFICIAL, OFFICIAL_ORIGIN, workers=28, rpm=1000),
    "pool": Source("pool", "fxpool", POOL, POOL_ORIGIN, workers=32, rpm=999999),
    "mirror": Source("mirror", "fxembed", MIRROR, None),
    "private": Source("private", "personal", "private_fx", None, "personal",
                      OPERATIONS - {"conversation"}, rpm=25, hourly=1200, daily=3000),
    "private_x": Source("private_x", "x", "private_x", "https://api.x.com", "personal",
                        frozenset(("statuses", "status")), rpm=1, daily=6),
    "twitterapi": Source("twitterapi", "twitterapi", "twitterapi", PAID_ORIGIN, "paid",
                         frozenset(("profile", "statuses", "status", "window"))),
}
FIXED_ORIGINS = frozenset(node.origin for node in _BUILTINS.values() if node.origin)


def checked_origin(value):
    # A deployment's administrator owns this allowlist. A job cannot add an origin.
    # No IP literals, scheme tricks, paths, userinfo, idna conversion, ports or query.
    if (not isinstance(value, str) or len(value) > 261 or not re.fullmatch(
        r"https://(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", value
    ) or value.endswith((".localhost", ".local", ".internal", ".lan", ".home.arpa"))
            or value in FIXED_ORIGINS):
        raise ConfigError("来源须为独立的 HTTPS 公网域名")
    return value


def validate(config):
    """Compile one complete candidate, independent of the file and runtime state."""
    if (type(config) is not dict or config.keys() != {"version", "sources"}
            or type(config["version"]) is not int or config["version"] != 1
            or type(config["sources"]) is not list or len(config["sources"]) > 64):
        raise ConfigError("需要 version 1 和至多 64 条 sources 配置")
    nodes = dict(_BUILTINS)
    seen, hosts = set(), set()
    for entry in config["sources"]:
        if type(entry) is not dict:
            raise ConfigError("来源必须为对象")
        name = entry.get("id")
        if (not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", name)
                or name in seen):
            raise ConfigError("来源 id 非法或重复")
        seen.add(name)
        keys = {"id", "enabled", "operations", "workers", "rpm"}
        if name in nodes:
            spec = nodes[name]
        else:
            keys.update(("origin", "driver"))
            if entry.get("driver") != "fxembed" or name in {node.provider for node in _BUILTINS.values()}:
                raise ConfigError("只能添加兼容的公开 FxEmbed 节点")
            host = checked_origin(entry.get("origin"))
            if host in hosts:
                raise ConfigError("来源地址重复")
            hosts.add(host)
            spec = Source(name, "fxembed", NODE + name, host)
        allowed = entry.get("operations", list(spec.operations))
        if (type(allowed) is not list or not allowed
                or not all(type(op) is str and op in spec.operations for op in allowed)
                or len(set(allowed)) != len(allowed)):
            raise ConfigError("来源不支持指定操作，或操作重复")
        options = {}
        for key in ("workers", "rpm", "hourly", "daily"):
            maximum = getattr(spec, key)
            if maximum is None:
                continue
            keys.add(key)
            if key == "workers" and name not in _BUILTINS:
                maximum = 8
            if key == "rpm" and name not in _BUILTINS:
                maximum = 1000
            if key in entry:
                if type(entry[key]) is not int or not 1 <= entry[key] <= maximum:
                    raise ConfigError(f"{key} 超出来源上限")
                options[key] = entry[key]
        if not entry.keys() <= keys or type(entry.get("enabled", True)) is not bool:
            raise ConfigError("存在未知字段或启用状态不正确")
        nodes[name] = replace(spec, enabled=entry.get("enabled", True),
                              operations=frozenset(allowed), **options)
    keys = [n.series for n in nodes.values() if n.peer]
    if len(keys) != len(set(keys)):
        raise ConfigError("来源统计标识冲突，请更换节点 ID")
    return MappingProxyType(nodes)


def _unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise ConfigError("来源配置字段重复")
    return result


def load(path, *, required=False):
    try:
        if path.parent.is_symlink():
            raise ConfigError("禁止从链接读取来源")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_BYTES
                    or info.st_uid not in (0, os.getuid()) or info.st_mode & 0o022):
                raise ConfigError("来源文件类型、所有者、权限或大小异常")
            raw = handle.read(_MAX_BYTES + 1)
            if len(raw) > _MAX_BYTES:
                raise ConfigError("来源文件太大")
        return validate(json.loads(raw.decode("utf8"), object_pairs_hook=_unique))
    except FileNotFoundError:
        if required:
            raise ConfigError("未找到指定的来源配置文件") from None
        return MappingProxyType(dict(_BUILTINS))
    except ConfigError:
        raise
    except (OSError, ValueError, RecursionError):
        raise ConfigError("无法读取来源配置") from None


@cache
def installed():
    return load(CONFIG)


def source(name):
    return installed()[name]


def mirrors(route=None, *, fallback=False):
    if os.getenv("FXEMBED_MIRROR_ENABLED", "1") != "1":
        return ()
    entries = []
    legacy = source("mirror")
    if legacy.enabled and (not route or legacy.permits(route)):
        host = os.getenv("FXEMBED_SECONDARY_ORIGIN", "").rstrip("/")
        if fallback and route == "profile" and not host:
            host = os.getenv("FXEMBED_PROFILE_ORIGIN", "").rstrip("/")
        if host and host != OFFICIAL_ORIGIN:
            entries.append(replace(legacy, origin=checked_origin(host)))
    if entries and any(n.origin == entries[0].origin for n in peers()):
        raise ConfigError("来源与本地镜像地址重复")
    return tuple(entries)


def peers(route=None):
    """Full public readers use the same code as the default anonymous reader."""
    if os.getenv("FXEMBED_MIRROR_ENABLED", "1") != "1":
        return ()
    return tuple(n for n in installed().values() if n.peer and n.enabled and (not route or n.permits(route)))


def public_labels():
    return {**PUBLIC_LABELS, **{n.provider: n.series for n in peers()}}


def by_origin(origin):
    return next((n for n in peers() if n.origin == origin), None)


def anonymous(provider):
    """Identify a public HTTP adapter independently from a transient outage."""
    return provider in (OFFICIAL, MIRROR) or any(n.provider == provider for n in peers())


def direct():
    default = source("official")
    return ((default,) if default.enabled else ()) + peers()


def permits_fallback(mode):
    """A fallback timeline can require both calls before the first page."""
    paid = source("twitterapi")
    return (paid.permits("status") if mode == "status" else
            mode == "timeline" and paid.permits("profile") and paid.permits("statuses"))


def operation(endpoint, params):
    parts = urlsplit(endpoint).path.strip("/").split("/")
    if parts[0] == "2":
        parts = parts[1:]
    if len(parts) == 2 and parts[0] in ("profile", "status", "conversation", "thread"):
        return "conversation" if parts[0] == "thread" else parts[0]
    if len(parts) == 3 and parts[0] == "profile":
        if parts[2] == "about":
            return "profile"
        if parts[2] == "statuses" and params.get("with_replies") == "true":
            return "replies"
        if parts[2] in ("statuses", "media", "articles"):
            return parts[2]
    return None


def personal_operation(payload):
    kind = payload.get("kind")
    if kind == "timeline":
        return ROUTE_FAMILY.get(payload.get("listing", "replies"))
    return kind if kind in ("profile", "status") else None


def describe(catalogue):
    """Config-only summary for trusted admin tools. Never export URLs or secrets."""
    return {
        n.id: {"driver": n.driver, "scope": n.scope, "enabled": n.enabled,
               "operations": sorted(n.operations), "workers": n.workers, "rpm": n.rpm,
               **({"series": n.series} if n.peer else {}),
               **{k: getattr(n, k) for k in ("hourly", "daily") if getattr(n, k) is not None}}
        for n in catalogue.values()
    }


def main():
    import argparse

    parser = argparse.ArgumentParser(description="离线校验来源配置并列出声明上限，不发请求，不变更运行配置")
    parser.add_argument("--check", type=Path, required=True, metavar="FILE")
    args = parser.parse_args()
    try:
        nodes = load(args.check, required=True)
    except ConfigError as exc:
        parser.error(str(exc))
    print(json.dumps(describe(nodes), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
