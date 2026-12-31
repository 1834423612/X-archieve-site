"""Opt-in local X OAuth client. No web routes, scheduler, database or archive imports."""

import argparse
import base64
import fcntl
import hashlib
import http.client
import json
import os
import re
import secrets
import stat
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl, quote, urlencode, urlsplit

from . import source_manager, source_registry

ROOT = Path(__file__).resolve().parents[1] / ".state" / "private-x"
LOOPBACK = ("127.0.0.1", 8766)
HOST = f"{LOOPBACK[0]}:{LOOPBACK[1]}"
REDIRECT = f"http://{HOST}/callback"
SCOPES = "tweet.read users.read"
FIELDS = {
    "tweet.fields": "attachments,author_id,conversation_id,created_at,lang,note_tweet,possibly_sensitive,public_metrics,referenced_tweets",
    "expansions": "attachments.media_keys",
    "media.fields": "alt_text,duration_ms,height,media_key,preview_image_url,type,url,variants,width",
}
LIMIT = 4 * 1024 * 1024


class Refused(Exception):
    """Only fixed, non-sensitive messages may be displayed."""


def utc(stamp):
    return datetime.fromtimestamp(stamp, UTC).isoformat(timespec="seconds")


@contextmanager
def private_directory():
    # Lock the directory itself, so replacing a file cannot bypass the shared quota.
    ROOT.parent.mkdir(mode=0o700, exist_ok=True)
    parent = ROOT.parent.lstat()
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid() or parent.st_mode & 0o022:
        raise Refused(".state 必须为当前用户拥有的目录，且其他用户不可写。")
    ROOT.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(ROOT, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        attrs = os.fstat(fd)
        if attrs.st_uid != os.getuid() or attrs.st_mode & 0o077:
            raise Refused("请检查 .state/private-x 的所有者和权限，目录应为 0700。")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused("另一条本地命令正在执行。") from None
        yield
    finally:
        os.close(fd)


def load(name):
    try:
        fd = os.open(ROOT / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as f:
        attrs = os.fstat(fd)
        if (
            not stat.S_ISREG(attrs.st_mode)
            or attrs.st_uid != os.getuid()
            or attrs.st_nlink != 1
            or attrs.st_mode & 0o077
            or attrs.st_size > 65536
        ):
            raise Refused("私有状态文件权限或格式不安全，已停止。")
        value = json.load(f)
        if not isinstance(value, dict):
            raise Refused("私有状态文件无效，已停止。")
        return value


def save(name, value):
    # NamedTemporaryFile uses O_EXCL and 0600. Never truncate through a symlink.
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=ROOT, delete=False) as f:
        path = Path(f.name)
        try:
            json.dump(value, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
            os.replace(path, ROOT / name)
        finally:
            path.unlink(missing_ok=True)


def callback_code(host, path, state):
    """None means ignore, an empty string is a validated denial."""
    if host != HOST or not path.startswith("/callback?") or "#" in path:
        return None
    try:
        query = parse_qs(path.split("?", 1)[1], keep_blank_values=True, max_num_fields=12)
    except ValueError:
        return None
    sent = query.get("state", [])
    if len(sent) != 1 or not sent[0].isascii() or not secrets.compare_digest(sent[0], state):
        return None
    if "error" in query:
        return "" if "code" not in query else None
    codes = query.get("code", [])
    if len(codes) == 1 and re.fullmatch(r"[!-~]{1,4096}", codes[0]):
        return codes[0]
    return None


def wait_for_code(url, state):
    result = None

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # Never log the request target, including OAuth codes.

        def do_GET(self):
            nonlocal result
            result = callback_code(self.headers.get("Host"), self.path, state)
            self.send_response(200 if result else 400)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            message = (
                "已收到授权码，请关闭本页并回到本地终端查看结果。" if result else "未收到有效授权。"
            )
            self.wfile.write(message.encode())

    class LocalServer(HTTPServer):
        def get_request(self):
            conn, addr = super().get_request()
            conn.settimeout(2)
            return conn, addr

        def handle_error(self, request, client_address):
            pass  # Client disconnects must not print callback data either.

    with LocalServer(LOOPBACK, Callback) as server:
        server.timeout = 1
        deadline = time.monotonic() + 180
        print("请在本机浏览器打开下面的 X 授权链接，勿转发。三分钟后失效。", url, sep="\n", flush=True)
        while result is None and time.monotonic() < deadline:
            server.handle_request()
    if not result:
        raise Refused("授权已取消或超时。")
    return result


def cooldown(headers, now):
    reset = now + 300
    retry = headers.get("retry-after", "")
    try:
        reset = max(
            reset,
            now + int(retry) if retry.isdecimal() else int(parsedate_to_datetime(retry).timestamp()),
        )
    except (TypeError, ValueError, OverflowError, OSError):
        pass
    for key in ("x-rate-limit-reset", "x-rate-limit-24hour-reset"):
        value = headers.get(key, "")
        if value.isdecimal():
            reset = max(reset, int(value))
    return reset if reset > now + 300 else now + 900


def request(path, quota, *, form=None, token=None):
    """Fixed host and HTTPS. No environment proxies, redirects, retries or cookies."""
    conn = http.client.HTTPSConnection("api.x.com", timeout=25)
    try:
        if form is not None:
            conn.request(
                "POST",
                path,
                body=urlencode(form),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
        else:
            conn.request("GET", path, headers={"Authorization": "Bearer " + token})
        response = conn.getresponse()
        headers = {k.lower(): v for k, v in response.getheaders()}
        if response.status == 429 or headers.get("x-rate-limit-remaining") == "0":
            quota["until"] = cooldown(headers, int(time.time()))
            save("quota.json", quota)
        if response.status != 200:
            raise Refused(f"X 返回 HTTP {response.status}，已停止。未跟随跳转或重试。")
        raw = response.read(LIMIT + 1)
        if len(raw) > LIMIT:
            raise Refused("响应过大，未保存。")
        body = json.loads(raw)
        if not isinstance(body, dict):
            raise Refused("响应格式无效。")
        return body
    finally:
        conn.close()


def valid_token(value):
    return isinstance(value, str) and re.fullmatch(r"[!-~]{1,8192}", value)


def login(client_id, quota):
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    state = secrets.token_urlsafe(32)
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": REDIRECT,
        "scope": SCOPES,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    url = "https://x.com/i/oauth2/authorize?" + urlencode(params, quote_via=quote)
    code = wait_for_code(url, state)
    issued = int(time.time())
    grant = request(
        "/2/oauth2/token",
        quota,
        form={
            "code": code,
            "client_id": client_id,
            "grant_type": "authorization_code",
            "redirect_uri": REDIRECT,
            "code_verifier": verifier,
        },
    )
    if (
        grant.get("token_type", "").lower() != "bearer"
        or not valid_token(grant.get("access_token"))
        or set(grant.get("scope", "").split()) != set(SCOPES.split())
        or "refresh_token" in grant
        or type(grant.get("expires_in")) is not int
        or grant["expires_in"] <= 30
    ):
        raise Refused("返回的令牌类型、时效或权限不符合只读要求。未保存新令牌。")
    expires = issued + min(grant["expires_in"], 7200) - 30
    save("token.json", {"token": grant["access_token"], "expires": expires})
    print("只读授权成功。本地使用截止", utc(expires))


def media_url(url):
    if not isinstance(url, str):
        return None
    parts = urlsplit(url)
    if parts.scheme == "https" and parts.netloc in {"pbs.twimg.com", "video.twimg.com"}:
        return url
    return None


def attachment(key, media):
    row = {k: media[k] for k in ("type", "width", "height", "duration_ms", "alt_text") if k in media}
    row.update(media_key=key, url=None)
    if media.get("type") == "photo":
        url = media_url(media.get("url"))
        if url:
            parts = urlsplit(url)
            if parts.netloc == "pbs.twimg.com" and parts.path.startswith("/media/"):
                args = [(k, v) for k, v in parse_qsl(parts.query) if k != "name"]
                url = parts._replace(query=urlencode([*args, ("name", "orig")])).geturl()
            row["url"] = url
    elif media.get("type") in ("video", "animated_gif"):
        row["preview_image_url"] = media_url(media.get("preview_image_url"))
        variants = [
            v
            for v in media.get("variants", [])
            if media_url(v.get("url"))
            and v.get("content_type", "").lower() in {"video/mp4", "application/x-mpegurl"}
        ]
        if variants:
            chosen = max(
                variants,
                key=lambda v: (v["content_type"].lower() == "video/mp4", v.get("bit_rate") or 0),
            )
            row.update({k: chosen[k] for k in ("url", "bit_rate", "content_type") if k in chosen})
    return row


def snapshot(kind, target, body):
    data = body.get("data")
    if (
        not data
        and kind == "timeline"
        and body.get("meta", {}).get("result_count") == 0
        and not body.get("errors")
    ):
        data = []
    if kind == "post" and isinstance(data, dict) and data.get("id") == target:
        data = [data]
    elif (
        kind != "timeline"
        or not isinstance(data, list)
        or len(data) > 5
        or (not data and body.get("errors"))
    ):
        raise Refused("未返回所请求的数据，未保存。")
    media = {m["media_key"]: m for m in body.get("includes", {}).get("media", [])}
    posts = []
    for row in data:
        if not re.fullmatch(r"[0-9]{1,19}", row["id"]) or (
            kind == "timeline" and row.get("author_id") != target
        ):
            raise Refused("返回的帖子或作者与请求不符，未保存。")
        post = {
            k: row[k]
            for k in (
                "id",
                "author_id",
                "created_at",
                "lang",
                "conversation_id",
                "possibly_sensitive",
                "public_metrics",
                "referenced_tweets",
            )
            if k in row
        }
        post["text"] = (row.get("note_tweet") or {}).get("text") or row.get("text")
        keys = row.get("attachments", {}).get("media_keys", [])
        post["media"] = [attachment(k, media.get(k, {})) for k in keys]
        posts.append(post)
    return {
        "source": "X API v2",
        "kind": kind,
        "target": target,
        "captured_at": utc(time.time()),
        "posts": posts,
        "has_next_page": bool(body.get("meta", {}).get("next_token")),
        "error_count": len(body.get("errors", [])),
    }


def quota_state(now):
    quota = load("quota.json")
    if quota is None:
        return {"times": [], "until": 0}
    times = quota["times"]
    if (
        not isinstance(times, list)
        or type(quota["until"]) is not int
        or any(type(t) is not int or t < 0 or t > now for t in times)
        or times != sorted(times)
    ):
        raise Refused("本机时间或限额记录异常，已停止。")
    quota["times"] = [t for t in times if t > now - 86400]
    return quota


def execute(args):
    command = args.command or "status"
    if command in ("post", "timeline") and not args.allow_billable_read:
        raise Refused("未联网。读取可能收费，确认后请在本次命令加 --allow-billable-read。")
    if command in ("status", "logout") and not ROOT.exists():
        print("只读工具未授权，未联网。")
        return
    with private_directory():
        if command == "logout":
            (ROOT / "token.json").unlink(missing_ok=True)
            print("已删除本机令牌，保留结果和限额记录。")
            return
        now = int(time.time())
        session = load("token.json")
        if session is not None and session["expires"] <= now:
            (ROOT / "token.json").unlink()
            session = None
        quota = quota_state(now)
        times = quota["times"]
        source = source_registry.source("private_x")
        allowed = max(
            quota["until"], times[-1] + 300 if times else 0, times[-source.daily] + 86400 if len(times) >= source.daily else 0
        )
        if command == "status":
            print("本地授权截止 " + utc(session["expires"]) if session else "未授权。")
            print(
                "过去 24 小时已尝试",
                len(times),
                "次。",
                "最早可读 " + utc(allowed) if allowed > now else "",
            )
            return
        if quota["until"] > now:
            raise Refused("X 限流冷却至 " + utc(quota["until"]))
        if command == "login":
            login(args.client_id, quota)
            return
        if not session or not valid_token(session["token"]):
            raise Refused("未授权或已过期，请先使用 login。")
        if allowed > now:
            raise Refused("已达本地读取限额。最早可读 " + utc(allowed))
        operation = "status" if command == "post" else "statuses"
        if not source.permits(operation):
            raise Refused("当前来源未启用这项查询，未联网。")
        # Reserve before connecting, including failed and interrupted reads.
        times.append(now)
        save("quota.json", quota)
        path = f"/2/tweets/{args.id}" if command == "post" else f"/2/users/{args.id}/tweets"
        fields = FIELDS if command == "post" else {**FIELDS, "max_results": 5}
        data = source_manager.run(
            source, operation, lambda: request(path + "?" + urlencode(fields), quota, token=session["token"]),
            scope="personal",
        )
        result = snapshot(command, args.id, data)
        name = f"{command}-{args.id}-{now}-{secrets.token_hex(4)}.json"
        save(name, result)
        print(
            "已在本机保存",
            len(result["posts"]),
            "条帖子，接口错误数",
            result["error_count"],
            ROOT / name,
        )


def identifier(value):
    if not re.fullmatch(r"[1-9][0-9]{0,18}", value):
        raise argparse.ArgumentTypeError("请输入 1–19 位数字 ID。")
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command")
    for name in ("status", "logout", "login", "post", "timeline"):
        sub = commands.add_parser(name, allow_abbrev=False)
        if name == "login":
            sub.add_argument("--client-id", required=True)
        if name in ("post", "timeline"):
            sub.add_argument("id", type=identifier)
            sub.add_argument(
                "--allow-billable-read", action="store_true", help="仅本次确认可能收费的读取"
            )
    args = parser.parse_args(argv)
    try:
        if args.command == "login" and not re.fullmatch(r"[A-Za-z0-9._~=-]{1,256}", args.client_id):
            raise Refused("请输入公开客户端的 Client ID。")
        execute(args)
    except Refused as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (
        KeyboardInterrupt,
        OSError,
        http.client.HTTPException,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        OverflowError,
    ):
        print("执行中止。请检查本机权限、网络和返回格式。未输出令牌或响应正文。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
