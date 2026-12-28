"""Opt in to bounded direct recovery on a specific Linux installation."""

import argparse
import hashlib
import json
import platform
import tempfile
from contextlib import contextmanager
from pathlib import Path
from threading import Condition

STATE = Path(__file__).resolve().parents[1] / ".state" / "media-fallback.json"
_changed = Condition()
_active = 0


def device():
    # A copied project (including .state) must not authorize a different host.
    machine = Path("/etc/machine-id").read_text().strip()
    if not machine or machine == "uninitialized":
        raise ValueError("缺少本机标识，无法启用直连补下载。")
    return hashlib.sha256(
        f"xarchive-media:{machine}:{platform.node()}".encode()
    ).hexdigest()


def limit():
    try:
        policy = json.loads(STATE.read_text())
        workers = policy["workers"]
        if type(workers) is int and 1 <= workers <= 4 and policy["device"] == device():
            return workers
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return 0


def configure(workers):
    if workers == 0:
        STATE.unlink(missing_ok=True)
        return
    if not 1 <= workers <= 4:
        raise ValueError("补下载并发范围为 1 到 4。")
    binding = device()
    STATE.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=STATE.parent, delete=False) as f:
        json.dump({"device": binding, "workers": workers}, f)
    Path(f.name).replace(STATE)


@contextmanager
def permit():
    global _active
    with _changed:
        while (count := limit()) and _active >= count:
            _changed.wait(timeout=1)
        if count:
            _active += 1
    try:
        yield bool(count)
    finally:
        if count:
            with _changed:
                _active -= 1
                _changed.notify()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="仅在本机对连续两次超出 Worker 资源限制的媒体启用直连。"
    )
    parser.add_argument(
        "workers",
        nargs="?",
        type=int,
        choices=range(5),
        help="0 关闭，1 到 4 启用并设置并发数。省略则查看状态。",
    )
    args = parser.parse_args()
    if args.workers is not None:
        configure(args.workers)
    n = limit()
    print(f"本机直连补下载已开启，最多 {n} 路。" if n else "本机直连补下载已关闭。")
