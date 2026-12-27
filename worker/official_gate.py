"""Share just the official provider's pause and recovery lease with our Worker."""

import json
import logging
import os
import re
from contextvars import ContextVar
from pathlib import Path

import urllib3

_ORIGIN = "https://fxtw-api.kjch.net"
_TOKEN = Path(__file__).resolve().parents[1] / ".state" / "fx-official-gate"
_pool = urllib3.PoolManager(timeout=urllib3.Timeout(connect=4, read=6), maxsize=3)
_probe = ContextVar("official_recovery_probe", default="")


def _path():
    filename = os.getenv("FXEMBED_GATE_TOKEN_FILE")
    if filename:
        return Path(filename)
    if os.getenv("FXEMBED_SECONDARY_ORIGIN", "").rstrip("/") == _ORIGIN and _TOKEN.exists():
        return _TOKEN
    return None


def _post(path, action, **headers):
    key = path.read_text().strip()
    if not re.fullmatch(r"[a-f0-9]{64}", key):
        raise ValueError("Invalid coordination token")
    response = _pool.request(
        "POST",
        _ORIGIN + "/_archive/official/" + action,
        headers={"Authorization": "Bearer " + key, **headers},
        retries=False,
        redirect=False,
    )
    if response.status != 200 or len(response.data) > 1024:
        raise ValueError("Coordinator unavailable")
    body = json.loads(response.data)
    if not isinstance(body, dict):
        raise ValueError("Invalid coordination response")
    return body


def enter():
    """Fail closed briefly without retrying the coordinator or the official API."""
    _probe.set("")
    path = _path()
    if not path:
        return 0
    try:
        reply = _post(path, "enter")
        wait = reply.get("wait")
        token = reply.get("probe")
        if type(wait) is not int or wait < 0 or not isinstance(token, str):
            return 60
        if token and not re.fullmatch("[a-f0-9-]{36}", token):
            return 60
        _probe.set(token)
        return wait
    except (OSError, ValueError, urllib3.exceptions.HTTPError):
        logging.warning("Official cooldown check unavailable, deferring public requests")
        return 60


def finish(delay):
    probe = _probe.get()
    _probe.set("")
    if not probe and delay <= 0:
        return
    path = _path()
    if not path:
        return
    try:
        if not _post(path, "finish", **{"X-Probe": probe, "X-Pause": str(int(delay))}).get("ok"):
            raise ValueError("Missing confirmation")
    except (OSError, ValueError, urllib3.exceptions.HTTPError):
        logging.warning("Could not publish cooldown result, keeping local safeguards")
