import unittest
from unittest.mock import patch

from verify import check_ninth_key, wait_for_recovery


class RecoveryTests(unittest.TestCase):
    def test_only_wait_for_admission_rejection(self):
        for status in (404, 500):
            with patch("verify.socket.create_connection") as connect:
                connect.return_value.__enter__.return_value.recv.side_effect = [
                    f"HTTP/1.1 {status} Error\r\n".encode(), b"HTTP/1.1 200 OK\r\n"]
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
        for arrival in (4.999, 5, 5.001):
            with (self.subTest(arrival=arrival),
                  patch("verify.time.monotonic", return_value=0) as clock,
                  patch("verify.time.sleep") as sleep,
                  patch("verify.socket.create_connection") as connect):
                def responses():
                    clock.return_value = 4
                    yield b"HTTP/1.1 503 Busy\r\n"
                    yield b"HTTP/1.1 20"
                    clock.return_value = arrival
                    yield b"0 OK\r\n"

                def advance(delay):
                    clock.return_value += delay

                sleep.side_effect = advance
                connect.return_value.__enter__.return_value.recv.side_effect = responses()
                if arrival < 5:
                    wait_for_recovery(1234, "/eight")
                else:
                    with self.assertRaises(TimeoutError):
                        wait_for_recovery(1234, "/eight")
                self.assertEqual(connect.call_count, 2)
                self.assertAlmostEqual(connect.call_args.kwargs["timeout"], 0.98)


if __name__ == "__main__":
    unittest.main()
