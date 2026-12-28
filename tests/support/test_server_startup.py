"""Verify ownership when a fixture fails before its Server constructor returns."""
from contextlib import closing
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import io
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from roxum_process import stop


def verifier(suite):
    spec = spec_from_file_location(suite, Path(__file__).resolve().parents[1] / suite / "verify.py")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class StartupFailure:
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.args = self.arguments(directory)
        launch = subprocess.Popen

        def start(args, **kwargs):
            if args[0] != "unused":
                return launch(args, **kwargs)
            self.stderr = kwargs["stderr"]
            self.addCleanup(self.stderr.close)
            if self.port is None:
                raise OSError("launch failed")
            script = f"import time; print({self.port!r}, flush=True); time.sleep(60)"
            self.process = launch([sys.executable, "-c", script], **kwargs)
            self.addCleanup(self.process.stdout.close)
            self.addCleanup(stop, self.process)
            return self.process

        self.enterContext(patch.object(subprocess, "Popen", side_effect=start))

    def test_launch_failure(self):
        self.port = None
        with self.assertRaisesRegex(OSError, "launch failed"):
            self.verify.Server(*self.args)
        self.assertTrue(self.stderr.closed)

    def assert_startup_failure(self, error, message):
        with self.assertRaisesRegex(error, message):
            self.verify.Server(*self.args)
        self.assertIsNotNone(self.process.returncode)
        self.assertTrue(self.process.stdout.closed)
        self.assertTrue(self.stderr.closed)

    def test_invalid_port(self):
        self.port = "bad-port"
        self.assert_startup_failure(ValueError, "bad-port")


class Debug(StartupFailure, unittest.TestCase):
    verify = verifier("debug")

    def arguments(self, directory):
        return "unused", []

    def test_shutdown_failure(self):
        self.port = 12345
        with patch.object(self.verify, "ready_workers", return_value=[1]):
            server = self.verify.Server(*self.args)
        self.process.terminate()
        self.process.wait(timeout=5)
        with self.assertRaisesRegex(RuntimeError, "server shutdown returned"):
            server.stop()
        self.assertTrue(self.stderr.closed)

    def test_no_workers(self):
        self.port = 12345
        self.assert_startup_failure(RuntimeError, "no worker")


class GracefulShutdown(StartupFailure, unittest.TestCase):
    verify = verifier("graceful-shutdown")

    def test_timeout_is_neither_eof_nor_refusal(self):
        connection = Mock()
        connection.sock.recv.side_effect = [b"", ConnectionResetError(), TimeoutError()]
        self.assertTrue(self.verify.closed_by_server(connection))
        self.assertTrue(self.verify.closed_by_server(connection))
        with self.assertRaises(TimeoutError):
            self.verify.closed_by_server(connection)
        with patch.object(self.verify.socket, "create_connection", side_effect=[ConnectionResetError(), ConnectionRefusedError(), TimeoutError()]):
            self.assertFalse(self.verify.refuses_connections(1))
            self.assertTrue(self.verify.refuses_connections(1))
            with self.assertRaises(TimeoutError):
                self.verify.refuses_connections(1)

    def test_drain_response(self):
        body = b"1\r\nx\r\n0\r\n\r\n"
        for status, chunks, valid in (
            (200, body, True), (500, body, False),
            (200, body[:-2], False), (200, body[:-1], False),
            (200, b"1\nx\r\n0\r\n\r\n", False),
            (200, b"1\r\nxXX0\r\n\r\n", False),
            (200, b"1\r\nx\r\n0\n\r\n", False),
        ):
            with self.subTest(status=status, chunks=chunks):
                sock = Mock()
                sock.makefile.return_value = io.BytesIO(
                    b"HTTP/1.1 %d OK\r\nTransfer-Encoding: chunked\r\n\r\n" % status + chunks)
                with closing(self.verify.DrainConnection("unused")) as connection:
                    connection.sock = sock
                    if valid:
                        self.assertEqual(connection.stream("/stream").read(), b"x")
                    else:
                        with self.assertRaises(RuntimeError):
                            connection.stream("/stream").read()

    def test_stream_ending_before_drain(self):
        body = b"data: tick\n\n"
        sock = Mock()
        sock.makefile.return_value = io.BytesIO(
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n%x\r\n%s\r\n0\r\n\r\n" % (len(body), body))
        with closing(self.verify.DrainConnection("unused")) as connection:
            connection.sock = sock
            response = connection.stream("/ticks")
            self.assertEqual(response.read(len(body)), body)
            server = Mock()
            with self.assertRaisesRegex(RuntimeError, "ended before drain"):
                self.verify.drain_streams([("/ticks", response)], server.signal, server.close)
            server.signal.assert_not_called()
            server.close.assert_called_once()

    def test_download_content_and_length(self):
        self.verify.check_download(b"x", 1)
        for data in (b"", b"y", b"xx"):
            with self.assertRaises(RuntimeError):
                self.verify.check_download(data, 1)

    def arguments(self, directory):
        return "unused", directory, 12345, 20000


class Files(unittest.TestCase):
    verify = verifier("files")

    def test_slow_reader_requires_started_transfer(self):
        with patch.object(self.verify.socket, "create_connection") as connect, patch.object(
            self.verify.http.client, "HTTPResponse"
        ) as response:
            response.return_value.__enter__.return_value.status = 503
            with self.assertRaisesRegex(RuntimeError, "interrupted file"):
                self.verify.check_slow_reader(1234, 1, "big.bin")
            connect.return_value.__exit__.assert_called_once()

    def test_missing_root_cannot_publish_port(self):
        self.enterContext(patch("roxum_process.os.killpg", side_effect=ProcessLookupError))
        for output, status in [("", 1), ("12345\n", 1), ("", 0)]:
            with self.subTest(output=output, status=status), patch.object(subprocess, "Popen") as launch:
                server = launch.return_value.__enter__.return_value
                server.communicate.return_value = (output, "public cannot be opened")
                server.returncode = status
                if output or status == 0:
                    with self.assertRaises(RuntimeError):
                        self.verify.check_missing_root("unused", ".")
                else:
                    self.verify.check_missing_root("unused", ".")

    def test_missing_root_timeout_reaps_child(self):
        launch = subprocess.Popen
        child = launch([sys.executable, "-c", "import time; time.sleep(60)"],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        self.addCleanup(stop, child)
        with patch.object(subprocess, "Popen", return_value=child), patch.object(
            child, "communicate", side_effect=subprocess.TimeoutExpired("unused", 30)
        ):
            with self.assertRaises(subprocess.TimeoutExpired):
                self.verify.check_missing_root("unused", ".")
        self.assertIsNotNone(child.returncode)
        self.assertTrue(child.stdout.closed and child.stderr.closed)


if __name__ == "__main__":
    unittest.main()
