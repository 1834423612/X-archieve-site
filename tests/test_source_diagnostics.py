import json
from unittest import TestCase
from unittest.mock import patch

from worker import provider_limit, source_diagnostics, sources
from worker.media import UpstreamError


class PublicDiagnostics(TestCase):
    def setUp(self):
        self.enterContext(patch.object(source_diagnostics, "_samples", source_diagnostics.buffer()))
        self.enterContext(patch.object(sources, "pace"))
        self.enterContext(patch.object(provider_limit, "official_gate")).enter.return_value = 0
        self.enterContext(patch.object(sources, "_pause_until", 0))
        manager = self.enterContext(patch("worker.sources.urllib3.PoolManager"))
        self.res = manager.return_value.__enter__.return_value.request.return_value.__enter__.return_value
        self.res.headers = {"CF-Cache-Status": "DYNAMIC", "Set-Cookie": "secret"}
        self.res.status = 500
        self.uri = sources.OFFICIAL + "/2/profile/id:9637410/statuses"

    def test_empty_500_and_success_history_strip_all_identity_and_untrusted_text(self):
        self.res.read.return_value = b'{"code":500,"results":[],"cursor":{"top":null,"bottom":null}}'
        with self.assertRaises(UpstreamError):
            sources.request_json(self.uri, {"count": 20, "cursor": "opaque"}, {})
        item = source_diagnostics.recent()[0]
        self.assertEqual((item["http"], item["code"], item["route"], item["results"]), (500, 500, "statuses", 0))
        self.assertEqual(item["pagination"], True)
        self.assertEqual(item["hasNext"], False)
        self.assertFalse(item["limitSignal"])
        self.res.status = 200
        self.res.read.return_value = b'{"code":200,"results":[{"text":"secret"}],"cursor":{"bottom":"opaque"}}'
        sources.request_json(self.uri, {"count": 20, "with_replies": "true"}, {})
        rows = source_diagnostics.recent()
        self.assertEqual((rows[0]["route"], rows[0]["results"], rows[0]["hasNext"]), ("replies", 1, True))
        self.assertEqual(len(rows), 2)
        for value in ("9637410", "opaque", "secret"):
            self.assertNotIn(value, json.dumps(rows))

    def test_body_limit_disguised_as_500_stays_distinct_and_never_records_error_text(self):
        self.res.read.return_value = b'{"code":500,"errors":[{"code":88,"message":"private details"}]}'
        with self.assertRaises(UpstreamError):
            sources.request_json(self.uri, {}, {})
        rows = source_diagnostics.recent()
        self.assertTrue(rows[0]["limitSignal"])
        self.assertNotIn("private details", json.dumps(rows))

    def test_only_safe_worker_reasons_and_canonical_partial_routes_survive(self):
        for reason in ("upstream_non_json", "private details", ["secret"]):
            source_diagnostics.observe(False, self.uri, {"partial": "1"}, 500, {}, {"reason": reason}, 14)
        self.assertEqual([r["reason"] for r in source_diagnostics.recent()], [None, None, "upstream_non_json"])
        for route in ("replies", "secret"):
            source_diagnostics.observe(
                False, self.uri, {"partial": "1"}, 200, {},
                {"source_route": route, "partial": True, "source_code": 500, "results": [{}]}, 200,
            )
        rows = source_diagnostics.recent()
        self.assertTrue(rows[0]["allowPartial"])
        self.assertEqual([r["supplement"] for r in rows[:2]], [None, "replies"])
        self.assertNotIn("secret", json.dumps(rows))

    def test_partial_keeps_both_layers_of_failure_with_no_freeform_details(self):
        item = {"code": 200, "partial": True, "source_code": 500,
                "source_reason": "upstream_http", "source_route": "statuses",
                "upstream_method": "UserMedia", "upstream_status": 404}
        source_diagnostics.observe(False, self.uri, {}, 200, {}, item, 4)
        row = source_diagnostics.recent()[0]
        self.assertEqual((row["reason"], row["upstreamMethod"], row["upstreamStatus"]),
                         ("upstream_http", "UserMedia", 404))
        item.update(upstream_method="secret", upstream_status=123456)
        source_diagnostics.observe(False, self.uri, {}, 200, {}, item, 4)
        row = source_diagnostics.recent()[0]
        self.assertIsNone(row["upstreamMethod"])
        self.assertIsNone(row["upstreamStatus"])

    def test_count_is_bounded_and_private_inputs_not_observed(self):
        for i in range(145):
            source_diagnostics.observe(True, self.uri, {}, 200, {}, {}, 100)
        self.assertLessEqual(len(source_diagnostics.recent()), 100)
        before = source_diagnostics.recent()
        source_diagnostics.observe(False, "https://example.invalid/private", {}, 200, {}, {}, 1)
        self.assertEqual(before, source_diagnostics.recent())
