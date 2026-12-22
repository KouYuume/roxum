import unittest
from unittest.mock import patch

from verify import wait_for_endless


class RecoveryTests(unittest.TestCase):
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
                    wait_for_endless(1234, b"GET /endless HTTP/1.1\r\n\r\n")
                else:
                    with self.assertRaises(TimeoutError):
                        wait_for_endless(1234, b"GET /endless HTTP/1.1\r\n\r\n")
                self.assertEqual(connect.call_count, 2)
                self.assertAlmostEqual(connect.call_args.kwargs["timeout"], 0.98)


if __name__ == "__main__":
    unittest.main()
