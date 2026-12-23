"""Negative controls for replies after an interrupted streaming response."""
import json
import unittest
from unittest.mock import patch

from slow_reader_test import STREAM_BYTES, STREAM_PART_BYTES, check_disconnect_log, quick_request


class RecoveryTests(unittest.TestCase):
    def test_probe_requires_a_complete_empty_200(self):
        head = b"HTTP/1.1 200 \r\nContent-Length: 0\r\n\r\n"
        for response in (head, b"HTTP/1.1 200 ", head[:-1], head + b"x", head.replace(b"200", b"503"),
                         head.replace(b"Length: 0", b"Length: 1"), head.replace(b"Content-Length: 0", b"Date: x"),
                         head.replace(b"Content-Length:", b"Transfer-Encoding: chunked\r\nContent-Length:")):
            with self.subTest(response=response), patch("slow_reader_test.socket.create_connection") as connect:
                client = connect.return_value.__enter__.return_value
                client.recv.side_effect = [response[:-1], response[-1:], b""]
                if response == head:
                    quick_request(1234)
                else:
                    with self.assertRaisesRegex(RuntimeError, "unexpected response"):
                        quick_request(1234)

    def test_only_interrupted_streams_from_original_workers_count(self):
        part = STREAM_PART_BYTES
        entry = dict(route="/stream-large", status=200, outcome="client_closed", body_bytes=part, pid=7, request_id="a")
        # Only complete writes before the final part count as an interrupted stream.
        for length in (0, 1, part - 1, part, part + 1, 2 * part, STREAM_BYTES - part,
                       STREAM_BYTES - 1, STREAM_BYTES, STREAM_BYTES + 1):
            with self.subTest(length=length):
                log = [json.dumps(dict(entry, body_bytes=length)).encode()]
                if length in (part, 2 * part, STREAM_BYTES - part):
                    check_disconnect_log(log, 1, {7})
                else:
                    with self.assertRaises(RuntimeError):
                        check_disconnect_log(log, 1, {7})
        for change in (dict(pid=8), dict(outcome="handled"), dict(outcome="timeout"), dict(status=503), dict(route="/")):
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                check_disconnect_log([json.dumps(dict(entry, **change)).encode()], 1, {7})

    def test_each_client_requires_its_own_disconnect_record(self):
        def record(request_id):
            return json.dumps(dict(route="/stream-large", status=200, outcome="client_closed",
                                   body_bytes=STREAM_PART_BYTES, pid=7, request_id=request_id)).encode()

        check_disconnect_log([record("a"), record("b")], 2, {7})
        for request_id in ("a", "", None):
            with self.subTest(request_id=request_id), self.assertRaisesRegex(RuntimeError, "request ID"):
                check_disconnect_log([record("a"), record(request_id)], 2, {7})


if __name__ == "__main__":
    unittest.main()
