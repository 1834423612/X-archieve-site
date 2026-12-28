import signal
import tempfile
import threading
import unittest
from pathlib import Path
from subprocess import TimeoutExpired
from unittest.mock import Mock, call, patch

from psycopg import OperationalError

from worker import jobs, supervisor
from worker.api import app


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "service.sock"
        self.stop = threading.Event()

    def test_probe_does_not_depend_on_postgres_or_disclose_failure_details(self):
        client = app.test_client()
        with (
            patch.dict("os.environ", ARCHIVE_PASSWORD=""),
            patch("worker.api.connect", side_effect=OperationalError("private DSN")) as db,
        ):
            self.assertEqual(client.head("/api/health").status_code, 200)
            db.assert_not_called()
            response = client.get("/api/health")
            self.assertEqual(response.status_code, 503)
            self.assertNotIn(b"private DSN", response.data)
        with patch.dict("os.environ", ARCHIVE_PASSWORD="test"):
            self.assertEqual(client.get("/api/health").status_code, 401)

    def test_stuck_lane_detected_even_if_peers_and_http_are_healthy(self):
        with patch("worker.supervisor.time.monotonic", return_value=10) as clock:
            worker = supervisor.Lane(name="mirror")
            with patch.object(worker, "is_alive", return_value=True):
                clock.return_value = 10 + supervisor.DRAIN + 1
                self.assertTrue(worker.stalled())
                worker.progress()
                self.assertFalse(worker.stalled())
                clock.return_value += 100
                # Wall clock may jump while a VM's monotonic clock pauses.
                self.assertTrue(worker.stalled(resumed=clock.return_value - 99))
                worker.progress()
                self.assertFalse(worker.stalled(resumed=clock.return_value - 99))
            self.assertFalse(worker.stalled())

    def test_idle_poll_also_reports_progress(self):
        lane = supervisor.Lane(name="source")
        with (
            patch.object(threading, "current_thread", return_value=lane),
            patch.object(lane, "progress") as pulse,
            patch("worker.jobs.tick", side_effect=lambda **kw: self.stop.set() or True),
        ):
            jobs.run_queue("download", self.stop)
            pulse.assert_called_once()

    def test_protected_probe_with_real_waitress(self):
        from concurrent.futures import ThreadPoolExecutor

        from worker import dev

        with (
            patch.dict("os.environ", ARCHIVE_PRODUCTION="1", ARCHIVE_PASSWORD="test"),
            patch("worker.dev.migrate"),
            patch("worker.dev.recover_exclusions"),
            patch("worker.jobs.queue_lanes", return_value=[]),
            patch("worker.private_runs.loop", side_effect=lambda event: event.wait(5)),
            patch("worker.dev.snapshot", side_effect=AssertionError("production reloader")),
            ThreadPoolExecutor(1) as executor,
        ):
            task = executor.submit(dev.serve, self.path, self.stop)
            try:
                # bind() creates the path before listen() accepts a probe.
                for _ in range(100):
                    if self.path.is_socket() and supervisor.responsive(self.path):
                        break
                    self.stop.wait(.01)
                else:
                    self.fail("Waitress did not become ready")
                self.assertTrue(supervisor.responsive(self.path))
            finally:
                self.stop.set()
            self.assertFalse(task.result(4))

    def test_single_owner_even_when_no_socket_is_listening(self):
        with supervisor.ownership(self.path), self.assertRaises(SystemExit), supervisor.ownership(self.path):
            self.fail("Duplicate worker tree")
        with supervisor.ownership(self.path):
            self.assertFalse(self.path.exists())

    def test_wake_and_short_network_failures_do_not_restart_healthy_child(self):
        child = Mock()
        child.poll.return_value = None
        # Simulate a laptop whose monotonic clock advances during sleep.
        with (
            patch("worker.supervisor.time.monotonic", side_effect=[0, 10, 1810, 1820]),
            patch("worker.supervisor.responsive", side_effect=[False, False, False, True]) as probe,
            patch.object(self.stop, "wait", side_effect=[False] * 4 + [True]),
            patch.object(self.stop, "is_set", return_value=True),
        ):
            supervisor.watch(child, self.path, self.stop)
        self.assertEqual(probe.call_count, 4)
        child.kill.assert_not_called()
        child.terminate.assert_called_once()
        child.wait.assert_called_once_with(timeout=supervisor.DRAIN)

    def test_hung_worker_reaped_before_restarting(self):
        child = Mock()
        child.poll.return_value = None
        child.wait.side_effect = [TimeoutExpired("worker", 1), -signal.SIGKILL]
        with (
            patch("worker.supervisor.time.monotonic", side_effect=range(0, 2000, 10)),
            patch("worker.supervisor.responsive", return_value=False) as probe,
            patch.object(self.stop, "wait", return_value=False),
        ):
            self.assertEqual(supervisor.watch(child, self.path, self.stop), -signal.SIGKILL)
        self.assertGreaterEqual(probe.call_count, 9)
        self.assertEqual(child.method_calls[-4:], [
            call.terminate(), call.wait(timeout=supervisor.GRACE), call.kill(), call.wait()
        ])

    def test_crash_backoff_is_bounded_and_intentional_shutdown_stays_stopped(self):
        waits = []

        def pause(seconds):
            waits.append(seconds)
            if len(waits) == 9:
                self.stop.set()

        with (
            patch("worker.supervisor.subprocess.Popen") as spawn,
            patch("worker.supervisor.watch", side_effect=[1] * 7 + [75, 1, 1]),
            patch.object(self.stop, "wait", side_effect=pause),
        ):
            supervisor.run(self.path, self.stop)
        self.assertEqual(waits, [1, 2, 4, 8, 16, 30, 30, 1, 2])
        self.assertEqual(spawn.call_count, 10)
        self.assertIn("--serve", spawn.call_args.args[0])
        self.assertEqual(len(spawn.call_args.kwargs["pass_fds"]), 1)
