"""Exercise public reader allocation with isolated PostgreSQL and local reply fixtures."""

from contextlib import nullcontext
from unittest import TestCase
from unittest.mock import patch

from worker import jobs, provider_limit, public_once, public_sources, sources
from worker.api import app
from worker.database import connect


class PublicReaderTests(TestCase):
    def setUp(self):
        # The production ranker keeps transient route health across reads.
        # Each scenario starts with two healthy candidates unless set below.
        self.enterContext(patch("worker.source_manager._gates", {}))
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.enterContext(
            patch("worker.api.connect", return_value=nullcontext(self.db))
        )
        self.enterContext(
            patch("worker.public_once.connect", return_value=nullcontext(self.db))
        )
        self.enterContext(patch("worker.pool_client.enabled", return_value=True))
        self.enterContext(patch.dict("os.environ", {"FXEMBED_SECONDARY_ORIGIN": ""}))
        self.client = app.test_client()

    def cool(self, provider):
        self.db.execute(
            "INSERT INTO provider_cooldowns(provider,retry_at) VALUES (%s,now()+interval '1 hour')",
            (provider,),
        )

    def test_new_handle_and_post_skip_cooling_official_on_first_lookup(self):
        self.cool(provider_limit.OFFICIAL)
        profile = {"id": "51", "screen_name": "alpha", "name": "Alice"}
        with (
            patch.object(sources, "request_json") as official,
            patch.object(
                sources,
                "_read_pool",
                side_effect=[
                    {"code": 200, "profile": profile},
                    {
                        "code": 200,
                        "status": {"id": "77", "text": "Post", "author": profile},
                    },
                ],
            ) as pool,
        ):
            for text in ("@alpha", "https://x.com/alpha/status/77"):
                result = self.client.post("/api/crawl/preview", json={"text": text})
                self.assertIsNotNone(result.json["author"], text)
                self.assertEqual(result.json["author"]["name"], "Alice")
            official.assert_not_called()
            self.assertEqual(pool.call_count, 2)
        self.assertEqual(
            self.client.post("/api/crawl", json={"text": "@alpha"}).status_code, 202
        )
        jobs.schedule(self.db)
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        job = jobs.claim(self.db, lane="pool")
        self.assertEqual(job["payload"]["handle"], "alpha")

    def test_cooling_all_or_restricted_subject_never_dispatches_preview(self):
        with patch.object(sources, "public_profile") as request:
            self.db.execute("""INSERT INTO remote_accounts(handle,reason)
                VALUES ('hidden','protected')""")
            self.assertIsNone(
                self.client.post("/api/crawl/preview", json={"text": "@hidden"}).json[
                    "author"
                ]
            )
            self.cool(provider_limit.POOL)
            self.cool(provider_limit.OFFICIAL)
            self.assertIsNone(
                self.client.post("/api/crawl/preview", json={"text": "@alpha"}).json[
                    "author"
                ]
            )
            request.assert_not_called()

    def test_manual_profile_and_section_use_available_readers(self):
        self.db.execute(
            "INSERT INTO targets(handle,user_id,source,state) VALUES ('alpha','51','fxembed','paused')"
        )
        self.cool(provider_limit.OFFICIAL)
        author = {"id": "51", "screen_name": "alpha", "name": "Alice"}
        with (
            patch.object(sources, "request_json") as official,
            patch.object(
                sources,
                "_read_pool",
                side_effect=[
                    {"code": 200, "profile": author},
                    {
                        "code": 200,
                        "results": [{"id": "77", "text": "Post", "author": author}],
                    },
                ],
            ) as pool,
        ):
            for section in ("profile", "statuses"):
                self.assertEqual(public_once.execute("alpha", section)["saved"], 1)
            official.assert_not_called()
            self.assertEqual(pool.call_count, 2)
        self.assertFalse(self.db.execute("SELECT FROM jobs").fetchall())

    def test_rotation_resumes_after_a_source_recovers_without_restarting(self):
        from worker import source_manager, source_registry

        candidates = public_sources.available(self.db, "profile")
        first = source_registry.source("official")
        # Emulate a prior request in the same process, including the window
        # where the other reader should take the next eligible head.
        with patch.object(source_manager, "monotonic", return_value=100):
            source_manager.run(first, "profile", lambda: {"code": 503}, scope="public")
            for _ in range(2):
                self.assertEqual(public_sources.read_head(candidates, str), provider_limit.POOL)
            # A different operation is unaffected.
            self.assertCountEqual([public_sources.read_head(candidates, str, operation="status") for _ in range(2)],
                                  candidates)
        with patch.object(source_manager, "monotonic", return_value=109):
            self.assertCountEqual([public_sources.read_head(candidates, str) for _ in range(2)], candidates)
            source_manager.run(first, "profile", lambda: {"code": 200}, scope="public")
            self.assertEqual(source_manager.snapshot(first, "profile")["failures"], 0)

    def test_fair_rotation_and_late_fence_before_io(self):
        seen = []

        def read(provider):
            seen.append(provider)
            return provider

        candidates = public_sources.available(self.db, "profile")
        for _ in range(4):
            public_sources.read_head(candidates, read)
        self.assertEqual(seen.count(provider_limit.OFFICIAL), 2)
        self.assertEqual(seen.count(provider_limit.POOL), 2)
        with patch.object(
            sources,
            "public_profile",
            side_effect=[provider_limit.Waiting(None, shared=True), {"id": "51"}],
        ) as request:
            profile = public_sources.read_head(
                candidates, lambda _: sources.public_profile("alpha")
            )
            self.assertEqual(profile["id"], "51")
            self.assertEqual(request.call_count, 2)

    def test_healthy_official_takes_over_pool_cooldown_and_an_explicit_wait_stops_rotation(
        self,
    ):
        self.cool(provider_limit.POOL)
        self.assertEqual(
            public_sources.available(self.db, "status"), [provider_limit.OFFICIAL]
        )
        seen = []

        def denied(provider):
            seen.append(provider)
            raise sources.UpstreamError(429, 60)

        with self.assertRaises(sources.UpstreamError):
            public_sources.read_head(
                [provider_limit.POOL, provider_limit.OFFICIAL], denied
            )
        self.assertEqual(len(seen), 1)

    def test_preview_explicit_wait_survives_submitting_the_same_target(self):
        # The selected route must match the simulated upstream, independent
        # of the last round-robin read in another preview.
        for index, provider in enumerate((provider_limit.OFFICIAL, provider_limit.POOL)):
            with self.subTest(provider=provider), self.db.transaction(force_rollback=True), (
                patch("worker.public_sources._turn", iter([index]))
            ), patch("worker.database.connect", return_value=nullcontext(self.db)):

                def limited(*args, provider=provider, **kwargs):
                    self.cool(provider)
                    error = sources.UpstreamError(429, 900)
                    error.limit_recorded = True
                    error.provider = provider
                    raise error

                with patch.object(sources, "public_profile", side_effect=limited) as read:
                    self.assertIsNone(
                        self.client.post(
                            "/api/crawl/preview", json={"text": "@alpha"}
                        ).json["author"]
                    )
                    read.assert_called_once()
                self.assertEqual(
                    self.client.post("/api/crawl", json={"text": "@alpha"}).status_code, 202
                )
                jobs.schedule(self.db)
                self.assertIsNone(jobs.claim(self.db, lane="pool"))
                self.assertIsNone(jobs.claim(self.db, lane="source"))
                self.assertIsNotNone(self.db.execute("SELECT 1 FROM public_target_holds WHERE provider=%s", (provider,)).fetchone())

    def test_unavailable_pool_before_request_does_not_drop_head(self):
        with (
            patch("worker.public_sources._turn", iter([0])),
            patch.object(
                sources,
                "public_profile",
                side_effect=[
                    sources.SourceError("No service configuration", "pool_unavailable"),
                    {"id": "7"},
                ],
            ) as request,
        ):
            self.assertEqual(
                public_sources.read_head(
                    [provider_limit.POOL, provider_limit.OFFICIAL],
                    lambda _: sources.public_profile("alpha"),
                ),
                {"id": "7"},
            )
            self.assertEqual(request.call_count, 2)
