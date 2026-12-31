import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from worker.backup import export_bundle, restore_bundle
from worker.database import connect
from worker.ingest import exclude, ingest_page, queue
from worker.jobs import claim, handle_failure, process
from worker.media import UpstreamError
from worker.sources import SourceError, fetch_page


def post(pid, parent=None, **fields):
    return {
        "id": pid,
        "author": {"id": "9", "screen_name": "sample"},
        "text": f"message {pid}",
        "replying_to": {"status": parent} if parent else None,
        **fields,
    }


def page(*replies, reported=3, cursor=None):
    return {
        "code": 200,
        "status": post("10", replies=reported),
        "replies": list(replies),
        "cursor": {"bottom": cursor},
    }


class PublicRoutes(unittest.TestCase):
    def test_new_and_fallback_routes_share_the_same_request_interval(self):
        from worker import sources

        clock = [100.0]
        calls = []

        def respond(*args, **kwargs):
            calls.append(clock[0])
            response = (
                request.return_value.__enter__.return_value.request.return_value.__enter__.return_value
            )
            response.status = 404 if len(calls) == 1 else 200
            response.headers = {}
            response.read.return_value = b'{"status":{"id":"10","text":"ok","author":{"id":"99"}}}'
            return response

        with (
            patch.dict("os.environ", {"ARCHIVE_PAGE_INTERVAL": "7"}),
            patch("worker.sources.urllib3.PoolManager") as request,
            patch("worker.sources._pause_until", {}),
            patch("worker.sources.time.monotonic", side_effect=lambda: clock[0]),
            patch(
                "worker.sources.time.sleep", side_effect=lambda t: clock.__setitem__(0, clock[0] + t)
            ),
        ):
            request.return_value.__enter__.return_value.request.return_value.__enter__.side_effect = (
                respond
            )
            with patch.object(sources, "_next_request", {}, create=True):
                fetch_page("fxembed", "status", "10", None)
        self.assertEqual(calls, [100.0, 107.0])

    def test_fallback_requires_matching_focal_post(self):
        for first in [
            UpstreamError(404),
            {"code": 204},
            {"status": {"type": "tombstone"}},
            {"status": post("11", quote=post("10"))},
            {"status": post("10", text="")},
        ]:
            with (
                self.subTest(first=first),
                patch(
                    "worker.sources.request_json",
                    side_effect=[first, {"code": 500}, {"tweet": post("10")}],
                ) as request,
            ):
                try:
                    posts, cursor = fetch_page("fxembed", "status", "10", None)
                except (UpstreamError, SourceError) as exc:
                    self.fail(f"Valid legacy response was missed: {exc}")
                self.assertEqual([p["id"] for p in posts], ["10"])
                self.assertIsNone(cursor)
                self.assertEqual(
                    [c.args[0] for c in request.call_args_list],
                    [
                        "https://api.fxtwitter.com/" + p
                        for p in ("2/conversation/10", "2/status/10", "status/10")
                    ],
                )

    def test_limit_and_access_errors_do_not_cascade(self):
        for code in [401, 403, 429]:
            with (
                self.subTest(code=code),
                patch(
                    "worker.sources.request_json", side_effect=[UpstreamError(code, 90), page()]
                ) as request,
            ):
                with self.assertRaises(UpstreamError) as caught:
                    fetch_page("fxembed", "status", "10", None)
                self.assertEqual((caught.exception.retry_after, request.call_count), (90, 1))


class Capture(unittest.TestCase):
    def test_thread_adds_author_replies_only_not_ancestors_or_unrelated_posts(self):
        body = page(post("11", "10"), reported=2)
        body["thread"] = [
            post("8"),
            post("10", "8"),
            post("12", "10"),
            post("13", "12"),
            post("14", "8"),
        ]
        self.fetch(body)
        self.assertEqual(self.progress()["reply_ids"], ["11", "12", "13"])
        self.assertEqual(self.progress()["direct_reply_ids"], ["11", "12"])
        self.assertFalse(
            self.db.execute("SELECT 1 FROM captured_items WHERE post_id IN ('8','14')").fetchone()
        )

    def test_reply_only_continuation_never_switches_to_a_paid_status_lookup(self):
        self.fetch(page(post("11", "10"), reported=2, cursor="next"))
        self.db.execute("UPDATE jobs SET run_after=now(),attempts=1")
        job = claim(self.db)
        with patch.dict(
            "os.environ", {"TWITTERAPI_IO_KEY": "dummy", "ARCHIVE_ENABLE_PAID_FALLBACK": "1"}
        ):
            handle_failure(self.db, job, UpstreamError(500))
        self.assertEqual(
            self.db.execute("SELECT payload->>'source' provider FROM jobs").fetchone()["provider"],
            "fxembed",
        )

    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        queue(self.db, "status", "capture", {"id": "10", "source": "fxembed", "scope": "capture"})

    def fetch(self, response):
        self.db.execute("UPDATE jobs SET run_after=now() WHERE dedupe_key='capture'")
        job = claim(self.db)
        with patch("worker.sources.request_json", return_value=response) as request:
            process(self.db, job)
        return request.call_args.args[1]

    def progress(self):
        return self.db.execute("SELECT * FROM source_progress WHERE scope='capture:fxembed'").fetchone()

    def test_full_quantum_still_obeys_only_the_normal_reply_page_interval(self):
        with patch.dict("os.environ", ARCHIVE_PAGES_PER_RUN="1", ARCHIVE_PAGE_INTERVAL="4"):
            self.fetch(page(post("11", "10"), cursor="next"))
            row = self.db.execute("""SELECT state, attempts, run_after=now()+interval '4 seconds' AS paced
                                     FROM jobs WHERE dedupe_key='capture'""").fetchone()
            self.assertEqual(row, {"state": "ready", "attempts": 0, "paced": True})
            self.assertEqual(self.progress()["cursor"], "next")
            self.assertIsNone(claim(self.db))
            self.assertEqual(self.fetch(page(post("12","10")))["cursor"], "next")

    def test_logical_restore_keeps_explicit_reply_label(self):
        self.fetch(page(post("11", "10", reply_visibility="probable_spam"), reported=1))
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "sample.zip"
            export_bundle(self.db, bundle)
            self.db.rollback()
            restore_bundle(self.db, bundle, Path(tmp))
        label = self.db.execute(
            "SELECT label,evidence FROM reply_labels WHERE post_id='11' AND parent_id='10'"
        ).fetchone()
        self.assertEqual(label, {"label": "probable_spam", "evidence": "item"})

    def test_cursor_dedup_and_restore_preserve_direct_and_nested_progress(self):
        self.fetch(page(post("11", "10"), post("12", "11"), post("11", "10"), cursor="next"))
        row = self.progress()
        self.assertEqual(row["cursor"], "next")
        self.assertEqual(
            (row["reply_count"], row["direct_reply_count"], row["reply_state"]), (2, 1, "partial")
        )
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "sample.zip"
            export_bundle(self.db, bundle)
            self.db.rollback()
            restore_bundle(self.db, bundle, Path(tmp))
        params = self.fetch(
            {"code": 200, "status": None, "replies": [post("12", "11"), post("13", "10")]}
        )
        self.assertEqual(params["cursor"], "next")
        row = self.progress()
        self.assertEqual(
            (row["reply_count"], row["direct_reply_count"], row["reported_replies"]), (3, 2, 3)
        )
        self.assertEqual((row["endpoint"], row["reply_state"]), ("fxembed-v2-conversation", "visible_only"))
        self.assertEqual(self.db.execute("SELECT count(*) AS n FROM captured_items").fetchone()["n"], 4)
        exclude(self.db, "12")
        self.assertEqual(self.progress()["reply_count"], 2)
        self.assertFalse(self.db.execute("SELECT 1 FROM source_records WHERE post_id='12'").fetchone())

    def test_partial_pages_keep_useful_replies_and_exclude_deleted_content(self):
        exclude(self.db, "13")
        self.fetch(page(post("11", "10"), post("12", "10", author={}), post("13", "10"), cursor="next"))
        self.assertTrue(
            self.db.execute(
                "SELECT 1 FROM post_relations WHERE source_post_id='11' AND target_post_id='10'"
            ).fetchone()
        )
        self.assertTrue(self.db.execute("SELECT 1 FROM parse_failures WHERE post_id='12'").fetchone())
        self.assertFalse(self.db.execute("SELECT 1 FROM source_records WHERE post_id='13'").fetchone())
        self.assertIsNone(self.progress()["cursor"])
        self.assertEqual(self.progress()["reply_count"], 1)

    def test_replies_download_media_and_do_not_replace_archived_text_with_blanks(self):
        ingest_page(self.db, {"posts": [post("10", text="full message")]})
        item = page(
            post(
                "11",
                "10",
                media={"all": [{"type": "photo", "url": "https://pbs.twimg.com/media/synthetic.png"}]},
            ),
            reported=1,
        )
        item["status"].update(
            text="",
            media={"all": [{"type": "video", "url": "https://video.twimg.com/media/synthetic.mp4"}]},
        )
        self.fetch(item)
        self.assertEqual(
            self.db.execute(
                "SELECT full_text FROM post_versions v JOIN posts p ON p.selected_version_id=v.version_id WHERE p.post_id='10'"
            ).fetchone()["full_text"],
            "full message",
        )
        self.assertEqual(
            [
                r["pid"]
                for r in self.db.execute(
                    "SELECT payload->>'post' AS pid FROM jobs WHERE job_type='download' ORDER BY pid"
                )
            ],
            ["10", "11"],
        )
        self.assertEqual(self.progress()["reply_state"], "endpoint_exhausted")

    def test_status_only_and_failure_preserve_prior_snapshot(self):
        with patch(
            "worker.sources.request_json",
            side_effect=[UpstreamError(404), {"status": post("10", replies=1)}],
        ):
            try:
                process(self.db, claim(self.db))
            except UpstreamError:
                self.fail("Status fallback was not attempted")
        row = self.progress()
        self.assertEqual((row["endpoint"], row["reply_state"]), ("fxembed-v2-status", "visible_only"))
        queue(self.db, "status", "again", {"id": "10", "source": "fxembed", "scope": "again"})
        job = claim(self.db)
        with (
            patch("worker.sources.request_json", side_effect=UpstreamError(404)),
            self.assertRaises(UpstreamError) as caught,
        ):
            process(self.db, job)
        handle_failure(self.db, job, caught.exception)
        self.assertEqual(
            self.db.execute(
                "SELECT reply_state FROM source_progress WHERE scope='again:fxembed'"
            ).fetchone()["reply_state"],
            "unavailable",
        )
        self.assertTrue(
            self.db.execute(
                "SELECT 1 FROM posts WHERE post_id='10' AND selected_version_id IS NOT NULL"
            ).fetchone()
        )

    def test_empty_followup_with_more_cursors_does_not_loop(self):
        self.fetch(page(post("11", "10"), cursor="next", reported=1))
        self.assertEqual(self.progress()["cursor"], "next")
        self.fetch(page(cursor="different", reported=1))
        self.assertIsNone(self.progress()["cursor"])
        self.assertEqual(
            self.db.execute("SELECT state FROM jobs WHERE dedupe_key='capture'").fetchone()["state"],
            "succeeded",
        )

    def test_finished_visible_replies_keep_counts_without_a_recency_pass(self):
        params = self.fetch(page(post("11", "10"), reported=3))
        self.assertEqual(params["ranking_mode"], "likes")
        row = self.progress()
        self.assertEqual((row["reply_count"], row["reply_state"], row["reported_replies"]), (1, "visible_only", 3))
        self.assertEqual(
            self.db.execute("SELECT state FROM jobs WHERE dedupe_key='capture'").fetchone()["state"],
            "succeeded",
        )
        exclude(self.db, "11")
        self.assertEqual(self.progress()["reply_state"], "visible_only")
        self.assertEqual(self.progress()["reply_count"], 0)

    def test_provider_cooldown_stops_other_jobs_not_downloads(self):
        job = claim(self.db)
        handle_failure(self.db, job, UpstreamError(429, 90))
        queue(self.db, "timeline", "other", {"handle": "other", "source": "fxembed"})
        self.assertIsNone(claim(self.db))
        queue(self.db, "download", "fake", {})
        self.assertEqual(claim(self.db)["job_type"], "download")

    def test_deleted_target_while_waiting_discards_whole_response(self):
        job = claim(self.db)

        def delayed(*args):
            exclude(self.db, "10")
            return page(post("11", "10"))

        with patch("worker.sources.request_json", side_effect=delayed):
            process(self.db, job)
        self.assertFalse(self.db.execute("SELECT 1 FROM captured_items").fetchone())

    def test_timeline_profile_404_uses_only_unambiguous_owner(self):
        self.db.execute("UPDATE jobs SET state='paused'")
        self.db.execute("INSERT INTO targets(handle,source) VALUES ('sample','fxembed')")
        queue(self.db, "timeline", "timeline", {"handle": "sample", "source": "fxembed"})
        with patch(
            "worker.sources.request_json", side_effect=[UpstreamError(404), {"results": [post("20")]}]
        ):
            try:
                process(self.db, claim(self.db))
            except UpstreamError:
                self.fail("Matching public timeline was missed")
        self.assertEqual(self.db.execute("SELECT user_id FROM targets").fetchone()["user_id"], "9")

    def test_restore_uses_newer_deletion_journal_for_reply_count_and_keeps_provenance(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict("os.environ", {"ARCHIVE_JOURNAL_DIR": tmp}),
        ):
            self.fetch(page(post("11", "10"), reported=1))
            root = Path(tmp)
            export_bundle(self.db, root / "before.zip")
            self.db.rollback()
            (root / "11").touch()
            restore_bundle(self.db, root / "before.zip", root)
            row = self.progress()
            self.assertEqual(
                (row["reply_count"], row["direct_reply_count"], row["reply_state"]), (0, 0, "visible_only")
            )
            self.assertEqual(
                self.db.execute(
                    "SELECT endpoint_name FROM raw_responses JOIN source_records USING(response_id) WHERE post_id='10'"
                ).fetchone()["endpoint_name"],
                "fxembed-v2-conversation",
            )

    def test_bad_cursor_does_not_discard_good_captures(self):
        try:
            self.fetch(page(post("11", "10"), reported=2, cursor=["malformed"]))
        except SourceError:
            self.fail("Bad cursor discarded the entire page")
        self.assertTrue(self.db.execute("SELECT 1 FROM source_records WHERE post_id='11'").fetchone())
        self.assertEqual(
            self.db.execute("SELECT state FROM jobs WHERE job_type='status'").fetchone()["state"],
            "paused",
        )
        self.assertIsNone(self.progress()["cursor"])

    def test_incomplete_media_does_not_replace_a_richer_snapshot(self):
        media = [
            {"kind": "image", "url": "https://pbs.twimg.com/media/synthetic.png?name=orig"},
            {"kind": "image", "url": "https://pbs.twimg.com/media/other.png?name=orig"},
        ]
        ingest_page(self.db, {"posts": [post("10", media=media)]})
        ingest_page(self.db, {"posts": [post("10", media=media[:1])]})
        self.assertEqual(
            self.db.execute(
                "SELECT count(*) n FROM posts p JOIN media_slots m ON p.selected_version_id=m.post_version_id WHERE p.post_id='10'"
            ).fetchone()["n"],
            2,
        )

    def test_continuation_failure_respects_retry_after_and_preserves_cursor(self):
        self.fetch(page(post("11", "10"), cursor="next", reported=3))
        self.db.execute("UPDATE jobs SET run_after=now()")
        job = claim(self.db)
        with (
            patch("worker.sources.request_json", side_effect=[UpstreamError(503, 91), page()]),
            self.assertRaises(UpstreamError) as caught,
        ):
            process(self.db, job)
        handle_failure(self.db, job, caught.exception)
        row = self.progress()
        self.assertEqual(
            (row["reply_state"], row["reply_count"], row["cursor"]), ("partial", 1, "next")
        )
        self.assertTrue(
            self.db.execute(
                "SELECT 1 FROM jobs WHERE state='ready' AND run_after>=now()+interval '91 seconds'"
            ).fetchone()
        )
