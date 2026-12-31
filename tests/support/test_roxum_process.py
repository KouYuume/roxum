import io
import threading
import os
import signal
import subprocess
import sys
import unittest
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from roxum_process import concurrent_probe, expect_marker_shutdown, await_contract_markers, check_contract_markers, check_keep_alive, expect_clean_shutdown, expect_contract_marker, resident_kib, stop


MARKER = b"roxum-contract-request-ok\n"


class CompletionTests(unittest.TestCase):
    def test_background_failure_reaches_caller(self):
        done = threading.Event()

        def probe():
            done.wait()
            raise TimeoutError("probe failed")

        with self.assertRaisesRegex(TimeoutError, "probe failed"):
            with concurrent_probe(probe, done):
                pass

    @patch("roxum_process.stop", return_value=0)
    def test_no_unconsumed_markers(self, _stop):
        for tracking in ("0", "1"):
            with patch.dict(os.environ, ROXUM_CONTRACT_ALLOC=tracking):
                with self.assertRaisesRegex(RuntimeError, "found 1"):
                    with expect_marker_shutdown(SimpleNamespace(stderr=io.StringIO(MARKER.decode()))):
                        pass

    @patch("roxum_process.os.killpg")
    def test_drain_wait_does_not_signal_twice(self, kill):
        process = SimpleNamespace(pid=123, poll=lambda: None, wait=lambda timeout: 0, returncode=0)
        with self.assertRaisesRegex(RuntimeError, "workers"):
            stop(process, timeout=0, signalled=True)
        kill.assert_any_call(123, signal.SIGKILL)
        self.assertNotIn((123, signal.SIGTERM), [call.args for call in kill.call_args_list])

    @patch("roxum_process.stop")
    def test_shutdown_requires_success_and_preserves_response_errors(self, stop):
        stop.return_value = 0
        with expect_clean_shutdown(None):
            pass
        for status in (-1, 1, 17):
            stop.return_value = status
            with self.assertRaisesRegex(RuntimeError, f"shutdown returned {status}"):
                with expect_clean_shutdown(None):
                    pass
        with self.assertRaisesRegex(ValueError, "bad response"):
            with expect_clean_shutdown(None):
                raise ValueError("bad response")
        self.assertEqual(stop.call_count, 5)

    @patch("roxum_process.stop", side_effect=RuntimeError("timeout"))
    def test_shutdown_timeout_preserves_response_failure(self, stop):
        with self.assertRaisesRegex(ValueError, "bad response") as failure:
            with expect_clean_shutdown(None):
                raise ValueError("bad response")
        self.assertIs(failure.exception.__cause__, stop.side_effect)
        with self.assertRaisesRegex(RuntimeError, "timeout"):
            with expect_clean_shutdown(None):
                pass

    @patch("roxum_process.os.killpg")
    def test_forced_shutdown_after_success_is_a_failure(self, kill):
        process = SimpleNamespace(pid=123, poll=lambda: None)
        with patch.object(process, "wait", create=True,
                          side_effect=[subprocess.TimeoutExpired("server", 10), -9]):
            with self.assertRaisesRegex(RuntimeError, "did not stop"):
                with expect_clean_shutdown(process):
                    pass
        self.assertEqual(kill.call_count, 2)

    @patch("roxum_process.os.killpg")
    def test_surviving_worker_fails_shutdown_even_after_supervisor_exit(self, kill):
        for already_exited in (True, False):
            kill.reset_mock()
            process = SimpleNamespace(pid=123, poll=lambda: 0 if already_exited else None,
                                      wait=lambda timeout: 0, returncode=0)
            with self.assertRaisesRegex(RuntimeError, "workers"):
                stop(process, timeout=0)
            kill.assert_called_with(123, signal.SIGKILL)

    @patch("roxum_process.os.killpg")
    @patch("roxum_process.stop", side_effect=RuntimeError("server workers did not stop"))
    def test_example_verifiers_propagate_worker_shutdown_failure(self, shutdown, _kill):
        root = Path(__file__).resolve().parents[2] / "integrations"
        for name in ("normalize-path", "cors", "set-header", "proxy-headers", "trace"):
            spec = spec_from_file_location(name, root / f"roxum-{name}/example/verify.py")
            example = module_from_spec(spec)
            spec.loader.exec_module(example)
            shutdown.reset_mock()
            with (
                self.subTest(name=name),
                patch.object(sys, "argv", ["verify.py", "app"]),
                patch.object(subprocess, "Popen") as launch,
                patch.object(example, "read_port"),
                patch.object(example, "ready_workers"),
                patch.object(example, "request", create=True, return_value=("id", "body")),
            ):
                launch.return_value.wait.return_value = 0
                with self.assertRaisesRegex(RuntimeError, "workers did not stop"):
                    if name == "proxy-headers":
                        example.run("app", lambda *_: None)
                    else:
                        example.main()
                shutdown.assert_called_once_with(launch.return_value)

    @patch("roxum_process.stop", side_effect=RuntimeError("server workers did not stop"))
    def test_middleware_verifiers_require_worker_exit(self, shutdown):
        for name in ("middleware", "router-middleware", "tags"):
            path = Path(__file__).resolve().parents[1] / name / "verify.py"
            spec = spec_from_file_location(name, path)
            verifier = module_from_spec(spec)
            spec.loader.exec_module(verifier)
            shutdown.reset_mock()
            with (
                self.subTest(name=name),
                patch.object(sys, "argv", ["verify.py", "app", "fallback"]),
                patch.object(subprocess, "Popen") as launch,
                patch.object(verifier, "read_port"),
                patch.object(verifier, "ready_workers"),
                patch.object(verifier, "request", create=True),
                patch.object(verifier, "CASES", [], create=True),
            ):
                with self.assertRaisesRegex(RuntimeError, "workers did not stop"):
                    verifier.main()
                shutdown.assert_called_once_with(launch.return_value)
                launch.return_value.stderr.read.assert_not_called()

    @patch("roxum_process.stop", side_effect=RuntimeError("server workers did not stop"))
    def test_shutdown_before_reading_stderr(self, shutdown):
        for name in ("replies", "router-scopes", "stages"):
            path = Path(__file__).resolve().parents[1] / name / "verify.py"
            spec = spec_from_file_location(name, path)
            verifier = module_from_spec(spec)
            spec.loader.exec_module(verifier)
            shutdown.reset_mock()
            with (
                self.subTest(name=name),
                patch.object(sys, "argv", ["verify.py", "app", "fallback"]),
                patch.object(subprocess, "Popen") as launch,
                patch.object(verifier, "read_port"),
                patch.object(verifier, "ready_workers"),
                patch.object(verifier, "check_reply", create=True, return_value=b"/link"),
                patch.object(verifier, "check", create=True),
                patch.object(verifier, "first_status_withheld", create=True, return_value=b"HTTP/1.1 401 "),
                patch.object(verifier, "expect_continue_then_body", create=True,
                             return_value=b"HTTP/1.1 100 HTTP/1.1 415 "),
                patch("socket.create_connection"),
            ):
                verifier.first_status_withheld.side_effect = [b"HTTP/1.1 401 ", b"HTTP/1.1 415 "]
                with self.assertRaisesRegex(RuntimeError, "workers did not stop"):
                    if name == "router-scopes":
                        verifier.run("app", [])
                    else:
                        verifier.main()
                shutdown.assert_called_once_with(launch.return_value)
                launch.return_value.stderr.read.assert_not_called()

    def test_connection_identity_and_close(self):
        original = object()
        for sock, close in ((original, False), (None, True), (object(), False), (original, True)):
            connection = SimpleNamespace(sock=sock)
            response = SimpleNamespace(will_close=close)
            if sock is original and not close:
                check_keep_alive(connection, original, response)
            else:
                with self.assertRaises(RuntimeError):
                    check_keep_alive(connection, original, response)

    @patch.dict(os.environ, ROXUM_CONTRACT_ALLOC="1")
    def test_exact_tracking_count(self):
        for count in (0, 1, 2, 3):
            output = "log " + MARKER.decode() + MARKER.decode() * count
            if count == 2:
                check_contract_markers(output, 2)
            else:
                with self.assertRaises(RuntimeError):
                    check_contract_markers(output, 2)

    @patch.dict(os.environ, ROXUM_CONTRACT_ALLOC="1")
    @patch("roxum_process.time.sleep")
    @patch("roxum_process.read_live_log")
    def test_live_markers(self, read_log, sleep):
        for observed in (4.999, 5.0, 5.001):
            read_log.side_effect = [MARKER.decode()]
            with self.subTest(observed=observed), patch("roxum_process.time.monotonic", side_effect=[0, observed]):
                if observed < 5:
                    await_contract_markers(None, 1)
                else:
                    with self.assertRaisesRegex(RuntimeError, "deadline"):
                        await_contract_markers(None, 1)
        read_log.side_effect = ["", MARKER.decode()]
        await_contract_markers(None, 1)
        sleep.assert_called_once()
        read_log.side_effect = [MARKER.decode() * 2]
        with self.assertRaises(RuntimeError):
            await_contract_markers(None, 1)
        read_log.side_effect = [""]
        with patch("roxum_process.time.monotonic", side_effect=[0, 5]), self.assertRaises(RuntimeError):
            await_contract_markers(None, 1)

    @patch.dict(os.environ, ROXUM_CONTRACT_ALLOC="0")
    def test_arena_has_no_markers(self):
        check_contract_markers("", 1)
        with self.assertRaises(RuntimeError):
            check_contract_markers(MARKER.decode(), 1)


class ResidentMemoryTests(unittest.TestCase):
    @patch("roxum_process.subprocess.check_output")
    def test_requires_a_positive_sample(self, output):
        for value in ("", "invalid", "-1", "0"):
            with self.subTest(value=value), self.assertRaises(RuntimeError):
                output.return_value = value
                resident_kib(42)
        output.return_value = "  1\n"
        self.assertEqual(resident_kib(42), 1)
        output.side_effect = subprocess.CalledProcessError(1, "ps")
        with self.assertRaises(subprocess.CalledProcessError):
            resident_kib(42)


class ContractMarkerTests(unittest.TestCase):
    def server(self, output):
        reader, writer = os.pipe()
        pipe = os.fdopen(reader, "rb")
        self.addCleanup(pipe.close)
        with os.fdopen(writer, "wb") as stream:
            stream.write(output)
        return SimpleNamespace(stderr=pipe)

    def test_deadline_includes_the_newline(self):
        # Advance time during the last read, after the pipe became readable.
        read = os.read
        for elapsed in (4.999, 5, 5.001):
            server = self.server(MARKER)
            with self.subTest(elapsed=elapsed), patch("roxum_process.time.monotonic", return_value=0) as clock:
                def timed_read(fd, size):
                    data = read(fd, size)
                    clock.return_value = elapsed if data.endswith(b"\n") else 1
                    return data

                with patch("roxum_process.os.read", timed_read):
                    if elapsed < 5:
                        expect_contract_marker(server)
                    else:
                        with self.assertRaisesRegex(RuntimeError, "within 5 s"):
                            expect_contract_marker(server)

    def test_one_marker_per_request(self):
        server = self.server(MARKER * 2)
        expect_contract_marker(server)
        expect_contract_marker(server)

    def test_eof_and_unexpected_output(self):
        for output in (b"", MARKER[:-1], b"other\n"):
            with self.subTest(output=output), self.assertRaisesRegex(RuntimeError, "unexpected allocator"):
                expect_contract_marker(self.server(output))


if __name__ == "__main__":
    unittest.main()
