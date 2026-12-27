from contextlib import ExitStack
from itertools import product
import unittest
from unittest.mock import patch

from verify import check_ninth_key, held, recover_reply, wait_for_recovery


BUSY = b"HTTP/1.1 503 Busy\r\nContent-Length: 0\r\n\r\n"
OK = b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\neight"


class RecoveryTests(unittest.TestCase):
    def test_admission_deadline_ends_before_the_final_response(self):
        busy = BUSY.replace(b"Content-Length:", b"Retry-After: 1\r\nContent-Length:")
        for elapsed in (4.999, 5, 5.001):
            with (self.subTest(elapsed=elapsed), ExitStack() as resources,
                  patch("verify.time.monotonic", return_value=0) as clock,
                  patch("verify.time.sleep"), patch("verify.socket.create_connection") as connect):
                def responses():
                    clock.return_value = 4
                    yield from (bytes([byte]) for byte in busy)
                    yield b""
                    clock.return_value = elapsed
                    yield from (bytes([byte]) for byte in b"HTTP/1.1 100 Continue\r\n\r\n")

                client = connect.return_value.__enter__.return_value
                client.recv.side_effect = responses()
                retries = []
                if elapsed < 5:
                    held(resources, 1234, "/three", recovery=retries)
                    client.settimeout.assert_called_with(10)
                else:
                    with self.assertRaises(TimeoutError):
                        held(resources, 1234, "/three", recovery=retries)
                self.assertEqual(retries, ["/three"])
                self.assertEqual(connect.call_count, 2)

    def test_admission_rejects_inconsistent_busy_replies(self):
        busy = BUSY.replace(b"Content-Length:", b"Retry-After: 1\r\nContent-Length:")
        for data in (BUSY, busy + b"x", busy.replace(b": 0", b": 1") + b"x",
                     busy.replace(b"Retry-After:", b"Retry-After: 2\r\nRetry-After:"),
                     busy.replace(b"Content-Length:", b"Transfer-Encoding: chunked\r\nContent-Length:")):
            with (self.subTest(data=data), ExitStack() as resources,
                  patch("verify.socket.create_connection") as connect):
                client = connect.return_value.__enter__.return_value
                client.recv.side_effect = [bytes([byte]) for byte in data] + [b"", b""]
                with self.assertRaises(RuntimeError):
                    held(resources, 1234, "/three", recovery=[])
                connect.assert_called_once()

    def test_stream_recovery_only_retries_a_limiter_rejection(self):
        for reply in ((503, "1", b""), (503, None, b""), (503, "1", b"unexpected"),
                      (500, None, b""), (200, None, b"first")):
            with self.subTest(reply=reply), patch("verify.get", side_effect=[reply, (200, None, b"firstsecond")]) as get:
                if reply == (503, "1", b""):
                    self.assertEqual(recover_reply(1234, "/stream", b"firstsecond"), 1)
                else:
                    with self.assertRaises(RuntimeError):
                        recover_reply(1234, "/stream", b"firstsecond")
                    get.assert_called_once()

    def test_stream_recovery_deadline_includes_the_last_byte(self):
        for elapsed in (4.999, 5, 5.001):
            with (self.subTest(elapsed=elapsed), patch("verify.time.monotonic", side_effect=[0, 0, elapsed]),
                  patch("verify.get", return_value=(200, None, b"firstsecond"))):
                if elapsed < 5:
                    self.assertEqual(recover_reply(1234, "/stream", b"firstsecond"), 0)
                else:
                    with self.assertRaises(TimeoutError):
                        recover_reply(1234, "/stream", b"firstsecond")

    def test_finite_recovery_requires_the_complete_reply(self):
        for data in (OK[:-1], OK + b"x", OK[:-5] + b"wrong", OK.replace(b": 5", b": 4"),
                     BUSY[:-1], BUSY + b"x"):
            with self.subTest(data=data), patch("verify.socket.create_connection") as connect:
                connect.return_value.__enter__.return_value.recv.side_effect = [data, b"", OK, b""]
                with self.assertRaises(RuntimeError):
                    wait_for_recovery(1234, "/eight")
                connect.assert_called_once()

    def test_finite_probe_size_limit(self):
        for size in (8191, 8192, 8193):
            with self.subTest(size=size), patch("verify.socket.create_connection") as connect:
                extra = b"X: " + b"x" * (size - len(OK) - 5) + b"\r\n"
                data = OK.replace(b"Content-Length:", extra + b"Content-Length:")
                connect.return_value.__enter__.return_value.recv.side_effect = [data[:8192], data[8192:], b""]
                if size <= 8192:
                    wait_for_recovery(1234, "/eight")
                else:
                    with self.assertRaisesRegex(RuntimeError, "oversized"):
                        wait_for_recovery(1234, "/eight")

    def test_only_wait_for_admission_rejection(self):
        for status in (404, 500):
            with patch("verify.socket.create_connection") as connect:
                connect.return_value.__enter__.return_value.recv.side_effect = [
                    f"HTTP/1.1 {status} Error\r\nContent-Length: 0\r\n\r\n".encode(), b"", OK, b""]
                with self.assertRaises(RuntimeError):
                    wait_for_recovery(1234, "/eight")
                connect.assert_called_once()

    def test_crash_must_identify_the_limit_and_route(self):
        expected = "GET /nine request_id=1: Concurrency: a request holds at most 8 keys"
        check_ninth_key(expected)
        for line in ("", "GET /nine request_id=1: other crash", expected.replace("/nine", "/other")):
            with self.assertRaises(RuntimeError):
                check_ninth_key(line)

    def test_reconnect_shares_the_original_deadline(self):
        for path, arrival in product(("/eight", "/endless"), (4.999, 5, 5.001)):
            with (self.subTest(path=path, arrival=arrival),
                  patch("verify.time.monotonic", return_value=0) as clock,
                  patch("verify.time.sleep") as sleep,
                  patch("verify.socket.create_connection") as connect):
                def responses():
                    clock.return_value = 4
                    if path == "/eight":
                        yield BUSY
                        yield b""
                        yield OK[:-1]
                    else:
                        yield b"HTTP/1.1 503 Busy\r\n"
                        yield b"HTTP/1.1 20"
                    clock.return_value = arrival
                    if path == "/eight":
                        yield OK[-1:]
                        yield b""
                    else:
                        yield b"0 OK\r\n"

                def advance(delay):
                    clock.return_value += delay

                sleep.side_effect = advance
                connect.return_value.__enter__.return_value.recv.side_effect = responses()
                if arrival < 5:
                    wait_for_recovery(1234, path)
                else:
                    with self.assertRaises(TimeoutError):
                        wait_for_recovery(1234, path)
                self.assertEqual(connect.call_count, 2)
                self.assertAlmostEqual(connect.call_args.kwargs["timeout"], 0.98)


if __name__ == "__main__":
    unittest.main()
