"""A failed observability check must leave no server or open output files."""
import socket
import socketserver
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import verify


class DeadlineTests(unittest.TestCase):
    def test_observation_must_finish_before_deadline(self):
        for elapsed in (4.999, 5, 5.001):
            with self.subTest(elapsed=elapsed), patch("verify.time.monotonic", side_effect=[0, 0, elapsed]):
                def observed(remaining):
                    self.assertEqual(remaining, 5)
                    return True

                if elapsed < 5:
                    verify.wait_for(observed, "record", 5)
                else:
                    with self.assertRaisesRegex(RuntimeError, "timed out"):
                        verify.wait_for(observed, "record", 5)


class CleanupTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name
        launch = subprocess.Popen

        def start(args, **kwargs):
            self.stderr = kwargs["stderr"]
            self.process = launch([sys.executable, "-c", "import time; print(1234, flush=True); time.sleep(60)"],
                                  **kwargs)
            self.addCleanup(self.stderr.close)
            self.addCleanup(self.process.stdout.close)
            self.addCleanup(verify.stop, self.process)
            return self.process

        self.enterContext(patch("verify.subprocess.Popen", side_effect=start))

    def assert_cleaned_up(self):
        self.assertIsNotNone(self.process.poll())
        self.assertTrue(self.process.stdout.closed)
        self.assertTrue(self.stderr.closed)

    def test_port_failure(self):
        with patch("verify.read_port", side_effect=RuntimeError("port unavailable")):
            with self.assertRaisesRegex(RuntimeError, "port unavailable"):
                verify.with_path("unused", self.directory)
        self.assert_cleaned_up()

    def test_failed_response_check(self):
        with patch.object(verify.Server, "request", return_value=(404, b"")):
            with self.assertRaisesRegex(RuntimeError, "route: expected"):
                verify.with_path("unused", self.directory)
        self.assert_cleaned_up()

    def test_drain_wait_failure(self):
        with self.assertRaises(subprocess.TimeoutExpired):
            with verify.running_server("unused", self.directory, "off") as server:
                # The fallback stop must be able to wait for the process normally.
                with patch.object(server.process, "wait", side_effect=subprocess.TimeoutExpired("server", 15)):
                    server.finish(signaled=True)
        self.assert_cleaned_up()

    def test_metrics_failure_closes_delay_listener(self):
        listener = socketserver.ThreadingTCPServer(("127.0.0.1", 0), verify.DelayHandler)
        self.addCleanup(listener.server_close)

        def fail(server, port, delay_port):
            with socket.create_connection(("127.0.0.1", delay_port), timeout=5) as client:
                client.sendall(b"1\n")
                with client.makefile("rb") as response:
                    self.assertEqual(response.readline(), b"done\n")
            raise RuntimeError("metrics unavailable")

        with (patch("verify.socketserver.ThreadingTCPServer", return_value=listener),
              patch("verify.check_metrics", fail)):
            with self.assertRaisesRegex(RuntimeError, "metrics unavailable"):
                verify.metrics("unused", self.directory)
        self.assert_cleaned_up()
        self.assertEqual(listener.socket.fileno(), -1)


if __name__ == "__main__":
    unittest.main()
