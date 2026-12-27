"""Offline tests only. Even the OAuth callback is simulated without a socket."""

import base64
import hashlib
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from worker import private_x as x


class PrivateXTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(tmp) / "private-x"
        self.enterContext(patch.object(x, "ROOT", self.root))
        self.now = self.enterContext(patch.object(x.time, "time", return_value=2_000_000_000))
        self.https = self.enterContext(patch.object(x.http.client, "HTTPSConnection"))
        self.callback = self.enterContext(patch.object(x, "wait_for_code", return_value="private-code"))
        self.confirm = "--allow-billable-read"
        self.token = {
            "token_type": "bearer",
            "access_token": "private-token",
            "expires_in": 7200,
            "scope": "tweet.read users.read",
        }

    def run_cli(self, *args, ok=True):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            result = x.main(list(args))
        self.assertEqual(result == 0, ok, out.getvalue())
        for secret in ["private-code", "private-token", "private-response"]:
            self.assertNotIn(secret, out.getvalue())
        return out.getvalue()

    def respond(self, body, status=200, headers=None):
        response = Mock(status=status)
        response.read.return_value = json.dumps(body).encode()
        response.getheaders.return_value = list((headers or {}).items())
        self.https.return_value.getresponse.return_value = response

    def login(self):
        self.respond(self.token)
        self.run_cli("login", "--client-id", "public_ID")
        return self.https.return_value.request.call_args

    def test_off_by_default_and_no_abbreviated_or_implicit_consent(self):
        self.run_cli()
        self.run_cli("post", "321", ok=False)
        self.run_cli("timeline", "321", self.confirm, ok=False)
        for args in [
            ("post", "321", "--allow"),
            ("post", "3/../9", self.confirm),
            ("timeline", "@name", self.confirm),
            ("post", "2" * 20, self.confirm),
        ]:
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                x.main(list(args))
        self.https.assert_not_called()
        self.callback.assert_not_called()

    def test_login_uses_s256_short_token_and_exact_scopes(self):
        request = self.login()
        url, state = self.callback.call_args.args
        query = parse_qs(urlsplit(url).query)
        self.assertTrue(url.startswith("https://x.com/i/oauth2/authorize?"))
        self.assertEqual(query["state"], [state])
        self.assertGreaterEqual(len(state), 32)
        self.assertEqual(query["scope"], ["tweet.read users.read"])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertEqual(query["redirect_uri"], ["http://127.0.0.1:8766/callback"])
        self.assertEqual(self.https.call_args.args[0], "api.x.com")
        self.assertEqual(request.args[:2], ("POST", "/2/oauth2/token"))
        form = parse_qs(request.kwargs["body"])
        verifier = form["code_verifier"][0]
        self.assertNotIn(verifier, url)
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        )
        self.assertEqual(query["code_challenge"], [challenge])
        self.assertEqual(form["code"], ["private-code"])
        self.assertNotIn("client_secret", form)
        self.assertNotIn("Authorization", request.kwargs["headers"])
        self.assertEqual(self.root.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.root / "token.json").stat().st_mode & 0o777, 0o600)
        self.now.return_value += 7200
        self.run_cli("post", "321", self.confirm, ok=False)
        self.assertFalse((self.root / "token.json").exists())
        self.assertEqual(self.https.call_count, 1)

    def test_no_wider_scope_or_refresh_credentials(self):
        for extra in [
            {"scope": "users.read tweet.read tweet.write"},
            {"refresh_token": "private-token"},
            {"access_token": "bad\r\nInjected:"},
        ]:
            self.respond({**self.token, **extra})
            self.run_cli("login", "--client-id", "public_ID", ok=False)
            self.assertFalse((self.root / "token.json").exists())

    def test_only_exact_callback_and_state_accepted(self):
        host = "127.0.0.1:8766"
        path = "/callback?state=abc&code=xyz"
        self.assertEqual(x.callback_code(host, path, "abc"), "xyz")
        for bad_path in [
            path + "&code=second",
            path + "&state=abc",
            path + "&error=denied",
            path.replace("abc", "wrong"),
            "/other?state=abc&code=xyz",
            "/callback?state=abc&code=",
            "https://elsewhere.invalid" + path,
        ]:
            self.assertIsNone(x.callback_code(host, bad_path, "abc"))
        self.assertIsNone(x.callback_code("outside.invalid", path, "abc"))
        self.assertEqual(x.callback_code(host, "/callback?state=abc&error=access_denied", "abc"), "")

    def test_media_links_and_own_text_only(self):
        self.login()
        self.respond(
            {
                "data": {
                    "id": "555",
                    "author_id": "77",
                    "text": "truncated",
                    "note_tweet": {"text": "full"},
                    "attachments": {"media_keys": ["A", "B", "M"]},
                },
                "includes": {
                    "media": [
                        {
                            "media_key": "B",
                            "type": "video",
                            "variants": [
                                {
                                    "content_type": "video/mp4",
                                    "bit_rate": 90,
                                    "url": "https://video.twimg.com/high.mp4",
                                },
                                {
                                    "content_type": "video/mp4",
                                    "bit_rate": 40,
                                    "url": "https://video.twimg.com/low.mp4",
                                },
                                {
                                    "content_type": "video/mp4",
                                    "bit_rate": 999,
                                    "url": "https://external.invalid/url",
                                },
                            ],
                        },
                        {"media_key": "A", "type": "photo", "url": "https://pbs.twimg.com/media/a.jpg"},
                        {"media_key": "unrelated", "url": "https://pbs.twimg.com/media/other.jpg"},
                    ]
                },
                "errors": [{"detail": "private-response"}],
            }
        )
        self.run_cli("post", "555", self.confirm)
        self.assertEqual(self.https.call_count, 2)
        request = self.https.return_value.request.call_args
        self.assertEqual(request.args[0], "GET")
        self.assertEqual(urlsplit(request.args[1]).path, "/2/tweets/555")
        self.assertEqual(request.kwargs["headers"]["Authorization"], "Bearer private-token")
        self.assertNotIn("Cookie", request.kwargs["headers"])
        (file,) = self.root.glob("post-555-*.json")
        self.assertEqual(file.stat().st_mode & 0o777, 0o600)
        (post,) = json.loads(file.read_text())["posts"]
        self.assertEqual(post["text"], "full")
        self.assertEqual(
            [m["url"] for m in post["media"]],
            ["https://pbs.twimg.com/media/a.jpg?name=orig", "https://video.twimg.com/high.mp4", None],
        )
        self.assertNotIn("private-response", file.read_text())
        self.assertNotIn("private-token", file.read_text())

    def test_one_page_shared_budget_and_logout_cannot_clear_history(self):
        self.login()
        for _ in range(6):
            self.respond(
                {
                    "data": [{"id": "555", "author_id": "77", "text": "t"}],
                    "meta": {"next_token": "not-used"},
                }
            )
            self.run_cli("timeline", "77", self.confirm)
            path = urlsplit(self.https.return_value.request.call_args.args[1])
            self.assertEqual(path.path, "/2/users/77/tweets")
            self.assertEqual(parse_qs(path.query)["max_results"], ["5"])
            self.run_cli("post", "555", self.confirm, ok=False)
            self.now.return_value += 300
        self.run_cli("logout")
        self.assertFalse((self.root / "token.json").exists())
        self.login()
        self.run_cli("post", "555", self.confirm, ok=False)
        self.assertEqual(self.https.call_count, 8)
        self.assertEqual(len(list(self.root.glob("timeline-*.json"))), 6)

    def test_block_redirects_and_respect_both_429_headers(self):
        self.login()
        for status in (302, 429):
            self.respond(
                {"detail": "private-response"},
                status,
                {
                    "Location": "https://external.invalid",
                    "Retry-After": "600",
                    "X-Rate-Limit-Reset": str(self.now.return_value + 1200),
                },
            )
            self.run_cli("post", "555", self.confirm, ok=False)
            self.now.return_value += 1200 if status == 302 else 601
        self.run_cli("post", "555", self.confirm, ok=False)
        self.assertEqual(self.https.call_count, 3)
        self.assertFalse(list(self.root.glob("post-*.json")))

    def test_fail_closed_on_unsafe_files_or_wrong_owner(self):
        self.login()
        self.respond({"data": [{"id": "999", "author_id": "different"}]})
        self.run_cli("timeline", "77", self.confirm, ok=False)
        self.assertFalse(list(self.root.glob("timeline-*.json")))
        self.now.return_value += 301
        os.chmod(self.root / "token.json", 0o644)
        self.run_cli("post", "555", self.confirm, ok=False)
        self.assertEqual(self.https.call_count, 2)

    def test_429_http_date_and_zero_remaining_honor_cooldown(self):
        from email.utils import formatdate

        now = self.now.return_value
        self.assertEqual(
            x.cooldown({"retry-after": formatdate(now + 3600, usegmt=True)}, now), now + 3600
        )
        self.login()
        self.respond(
            {"data": {"id": "555", "author_id": "77", "text": "t"}},
            headers={"X-Rate-Limit-Remaining": "0", "X-Rate-Limit-Reset": str(now + 1500)},
        )
        self.run_cli("post", "555", self.confirm)
        self.now.return_value += 1200
        self.run_cli("post", "555", self.confirm, ok=False)
        self.assertEqual(self.https.call_count, 2)

    def test_interrupted_read_is_counted_and_exclusive(self):
        self.login()
        with x.private_directory():
            self.run_cli("post", "555", self.confirm, ok=False)
        self.https.return_value.getresponse.side_effect = TimeoutError("private-response")
        self.run_cli("post", "555", self.confirm, ok=False)
        self.run_cli("post", "555", self.confirm, ok=False)
        self.assertEqual(self.https.call_count, 2)

    def test_token_link_refused_without_following_it(self):
        self.login()
        other = self.root.parent / "fixture"
        other.write_text("private-response")
        path = self.root / "token.json"
        path.unlink()
        path.symlink_to(other)
        self.run_cli("post", "555", self.confirm, ok=False)
        self.assertEqual(other.read_text(), "private-response")
        self.assertEqual(self.https.call_count, 1)
