import signal
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from worker import jobs


class StandaloneWorkerTests(unittest.TestCase):
    def test_sigterm_drains_active_export_before_standalone_exit(self):
        handlers = {}
        started = threading.Event()
        draining = threading.Event()
        finish = threading.Event()
        finished = threading.Event()
        lanes = {}

        def run(lane, stopped):
            lanes[lane] = stopped
            if lane == "export":
                started.set()
                if stopped.wait(4):
                    draining.set()
                if finish.wait(4):
                    finished.set()
            else:
                stopped.wait(4)

        with (
            patch.dict("os.environ", {"ARCHIVE_MEDIA_WORKERS": "0"}),
            patch("signal.signal", side_effect=handlers.__setitem__),
            patch("worker.jobs.migrate"),
            patch("worker.backup.recover_exclusions"),
            patch("worker.jobs.run_queue", side_effect=run),
            ThreadPoolExecutor(1) as runner,
        ):
            task = runner.submit(jobs.main)
            try:
                self.assertTrue(started.wait(2))
                handlers[signal.SIGTERM](signal.SIGTERM, None)
                self.assertTrue(draining.wait(2))
                self.assertFalse(task.done())
            finally:
                finish.set()
                for stopped in list(lanes.values()):
                    stopped.set()
            task.result(timeout=2)
        self.assertTrue(finished.is_set())
        self.assertEqual(set(lanes), {"archive", "export"})
        self.assertIn(signal.SIGINT, handlers)
