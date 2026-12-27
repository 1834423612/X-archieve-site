import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from worker import official_gate as gate


class GateTests(TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        token = Path(folder) / "token"
        token.write_text("a" * 64)
        self.enterContext(patch.dict("os.environ", {"FXEMBED_GATE_TOKEN_FILE": str(token)}))
        self.request = self.enterContext(patch.object(gate._pool, "request"))

    def reply(self, **data):
        self.request.return_value = SimpleNamespace(status=200, data=json.dumps(data).encode())

    def test_stops_while_paused_or_if_coordinator_cannot_answer(self):
        self.reply(wait=447, probe="")
        self.assertEqual(gate.enter(), 447)
        self.reply(wait="invalid")
        self.assertGreater(gate.enter(), 0)
        self.request.side_effect = TimeoutError()
        self.assertGreater(gate.enter(), 0)

    def test_normal_call_needs_one_check_and_never_follows_a_redirect(self):
        self.reply(wait=0, probe="")
        self.assertEqual(gate.enter(), 0)
        gate.finish(0)
        self.assertEqual(self.request.call_count, 1)
        call = self.request.call_args
        self.assertEqual(call.args, ("POST", "https://fxtw-api.kjch.net/_archive/official/enter"))
        self.assertFalse(call.kwargs["redirect"])
        self.assertFalse(call.kwargs["retries"])

    def test_probe_is_consumed_once_and_an_unrelated_limit_is_always_forwarded(self):
        self.reply(wait=0, probe="7191cb17-19bc-4000-9000-ace5cdf8c456")
        self.assertEqual(gate.enter(), 0)
        self.reply(ok=True)
        gate.finish(0)
        self.assertEqual(
            self.request.call_args.kwargs["headers"]["X-Probe"],
            "7191cb17-19bc-4000-9000-ace5cdf8c456",
        )
        gate.finish(0)
        self.assertEqual(self.request.call_count, 2)
        gate.finish(620)
        self.assertEqual(self.request.call_args.kwargs["headers"]["X-Pause"], "620")
        self.assertEqual(self.request.call_args.kwargs["headers"]["X-Probe"], "")
