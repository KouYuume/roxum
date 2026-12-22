import unittest
from unittest.mock import Mock, call, patch

from http_status import read_status


class StatusTests(unittest.TestCase):
    @patch("http_status.time.monotonic", return_value=0)
    def test_every_split_including_crlf(self, clock):
        for code in (100, 200, 403, 408, 413, 503):
            line = f"HTTP/1.1 {code} \r\n".encode()
            for split in range(1, len(line)):
                with self.subTest(code=code, split=split):
                    client = Mock()
                    client.recv.side_effect = [line[:split], line[split:] + b"Content-Length: 0\r\n\r\n"]
                    self.assertEqual(read_status(client, 5), code)
                    self.assertEqual(client.recv.call_count, 2)

    @patch("http_status.time.monotonic", return_value=0)
    def test_header_cannot_complete_a_broken_status_line(self, clock):
        for ending in (b"\r", b"\n"):
            with self.subTest(ending=ending):
                client = Mock()
                client.recv.side_effect = [b"HTTP/1.1 200 OK" + ending, b"Content-Length: 0\r\n"]
                with self.assertRaises(RuntimeError):
                    read_status(client, 5)

    @patch("http_status.time.monotonic", return_value=0)
    def test_incomplete_or_invalid_line(self, clock):
        for line in (b"", b"HTTP/1.1 40", b"HTTP/1.1 403 Forbidden\r",
                     b"HTTP/1.1 20 OK\r\n", b"HTTP/1.1 2000 OK\r\n", b"HTTP/1.1 2xx OK\r\n"):
            with self.subTest(line=line):
                client = Mock()
                client.recv.side_effect = [line, b""]
                with self.assertRaises(RuntimeError):
                    read_status(client, 5)

    @patch("http_status.time.monotonic", return_value=0)
    def test_line_limit_includes_crlf(self, clock):
        for size in (8191, 8192, 8193):
            with self.subTest(size=size):
                line = b"HTTP/1.1 200 ".ljust(size - 2, b"x") + b"\r\n"
                client = Mock()
                client.recv.side_effect = [line[:8190], line[8190:8192]]
                if size <= 8192:
                    self.assertEqual(read_status(client, 5), 200)
                else:
                    with self.assertRaisesRegex(RuntimeError, "exceeds"):
                        read_status(client, 5)
                client.recv.assert_called_with(2)

    def test_fragments_share_one_deadline(self):
        for arrival in (4.999, 5, 5.001):
            with self.subTest(arrival=arrival), patch("http_status.time.monotonic", return_value=0) as clock:
                def fragments():
                    clock.return_value = 4
                    yield b"HTTP/1.1 20"
                    clock.return_value = arrival
                    yield b"0 OK\r\n"

                client = Mock()
                client.recv.side_effect = fragments()
                if arrival < 5:
                    self.assertEqual(read_status(client, 5), 200)
                else:
                    with self.assertRaises(TimeoutError):
                        read_status(client, 5)
                self.assertEqual(client.settimeout.call_args_list, [call(5), call(1)])


if __name__ == "__main__":
    unittest.main()
