"""Negative controls for replies after an interrupted streaming response."""
import socket
import json
import unittest
from unittest.mock import Mock, patch

import empty_response

from large_body_test import read_response
from slow_reader_test import (STREAM_BYTES, STREAM_PART_BYTES, check_disconnect_log, check_echoes,
                              exchange_until, quick_request, read_large, read_stream_to_end, send_all_nonblocking)


class RecoveryTests(unittest.TestCase):
    def test_replacement_must_complete_before_deadline(self):
        full = b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"
        for done in (2.999, 3.000, 3.001):
            sock = Mock()
            sock.recv.side_effect = [full, b""]
            with patch("empty_response.time.monotonic", side_effect=[1, 2, done]):
                if done < 3:
                    empty_response.read_response(sock, close=True, deadline=3)
                else:
                    with self.assertRaises(TimeoutError):
                        empty_response.read_response(sock, close=True, deadline=3)

    def test_status_line_reason_phrase_boundaries(self):
        for reason, valid in ((b"", True), (b"\t", True), (b" ", True), (b"~", True), (b"\x80\xff", True),
                              (b"\x00", False), (b"\x08", False), (b"\x1f", False), (b"\x7f", False),
                              (b"OK\r", False), (b"OK\nTransfer-Encoding: chunked", False)):
            for close in (False, True):
                with self.subTest(reason=reason, close=close):
                    sock = Mock()
                    sock.recv.side_effect = [b"HTTP/1.1 200 " + reason + b"\r\nContent-Length: 0\r\n\r\n", b""]
                    if valid:
                        empty_response.read_response(sock, close=close)
                    else:
                        with self.assertRaises(RuntimeError):
                            empty_response.read_response(sock, close=close)

    def test_empty_reply_requires_complete_exact_framing(self):
        full = b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"
        for wire in (b"HTTP/1.1 200 ", full[:-1], full + b"x", full.replace(b": 0", b": 1"),
                     full[:-2] + b"Transfer-Encoding: chunked\r\n\r\n",
                     full[:-2] + b"Content-Length: 0\r\n\r\n"):
            for close in (False, True):
                sock = Mock()
                sock.recv.side_effect = [wire, b""]
                with self.assertRaises(RuntimeError):
                    empty_response.read_response(sock, close=close)

    def test_pipeline_requires_every_last_byte(self):
        client = Mock()
        client.send.side_effect = [1, BlockingIOError(), 1]
        send_all_nonblocking([(client, b"ab")], 5)
        client.send.assert_called_with(b"b")
        for remaining in (1, 2):
            with self.subTest(remaining=remaining):
                client.send.side_effect = [2 - remaining]
                with patch("slow_reader_test.time.sleep") as sleep:
                    with patch("slow_reader_test.time.monotonic", side_effect=lambda: sleep.call_count):
                        with self.assertRaisesRegex(RuntimeError, f"{remaining} bytes unsent"):
                            send_all_nonblocking([(client, b"ab")], 5)

    def test_upload_count_must_match_declared_length(self):
        body = b"67108864"
        for length in (7, 8, 9):
            client = Mock()
            client.recv.side_effect = [b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % length + body, b""]
            with self.subTest(length=length):
                if length == len(body):
                    self.assertEqual(read_response(client)[1], body)
                else:
                    with self.assertRaises(RuntimeError):
                        read_response(client)

    @patch("slow_reader_test.LARGE_BYTES", 2)
    def test_large_response_requires_one_exact_length_and_no_transfer_encoding(self):
        length = b"Content-Length: 2\r\n"
        for fields, valid in (
            (length, True),
            (b"content-length: 2\r\n", True),
            (b"", False),
            (b"Content-Length: 1\r\n", False),
            (b"Content-Length: 3\r\n", False),
            (length + length.lower(), False),
            (length + b"Content-Length: 3\r\n", False),
            (length + b"Transfer-Encoding: chunked\r\n", False),
        ):
            with self.subTest(fields=fields):
                client = Mock()
                client.recv.side_effect = [b"HTTP/1.1 200 OK\r\n" + fields + b"\r\nx", b"x"]
                if valid:
                    read_large(client)
                else:
                    with self.assertRaises(RuntimeError):
                        read_large(client)

    @patch("slow_reader_test.LARGE_BYTES", 2)
    def test_incomplete_header_parsing_cannot_hide_conflicting_framing(self):
        for trailing in (b"Transfer-Encoding: chunked", b"Content-Length: 3"):
            with self.subTest(trailing=trailing):
                wire = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nBroken\r\n" + trailing + b"\r\n\r\nxx"
                client = Mock()
                client.recv.return_value = wire
                with self.assertRaises(RuntimeError):
                    read_large(client)
                with self.assertRaises(RuntimeError):
                    check_echoes(wire, 1, b"xx")

    def test_echo_requires_exact_content_and_no_extra_bytes(self):
        head = b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\n"
        check_echoes((head + b"hello") * 2, 2, b"hello")
        for body in (b"", b"hell", b"other", b"hello!"):
            with self.subTest(body=body), self.assertRaises(RuntimeError):
                check_echoes(head + body, 1, b"hello")
        client = Mock()
        client.recv.side_effect = [head + b"hell", b""]
        with patch("slow_reader_test.select.select", return_value=([client], [], [])):
            with self.assertRaisesRegex(RuntimeError, "EOF"):
                exchange_until(client, b"", b"\r\n\r\nhello", 1)

    @patch("slow_reader_test.STREAM_BYTES", 2)
    def test_stream_requires_exact_body_and_complete_termination(self):
        head = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
        for extra in (b"Content-Length: 2", b"Transfer-Encoding: gzip"):
            sender, client = socket.socketpair()
            with self.subTest(extra=extra), sender, client:
                sender.sendall(head[:-2] + b"Broken\r\n" + extra + b"\r\n\r\n2\r\nxx\r\n0\r\n\r\n")
                sender.shutdown(socket.SHUT_WR)
                with self.assertRaises(RuntimeError):
                    read_stream_to_end(client)
        body = b"2\r\nxx\r\n"
        end = b"0\r\n\r\n"
        for wire, valid in (
            (body + end, True),
            (b"1\r\nx\r\n1\r\nx\r\n" + end, True),
            (b"2\r\nxy\r\n" + end, False),
            (body + b"1\r\nz\r\n" + end, False),
            (body[:-2] + end, False),
            (body + end[:-2], False),
            (body + end[:-1], False),
            (body + end + b"z", False),
            (body + end + end, False),
        ):
            with self.subTest(wire=wire):
                sender, client = socket.socketpair()
                with sender, client:
                    sender.sendall(head + wire)
                    sender.shutdown(socket.SHUT_WR)
                    if valid:
                        self.assertEqual(read_stream_to_end(client), 2)
                    else:
                        with self.assertRaises(RuntimeError):
                            read_stream_to_end(client)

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
