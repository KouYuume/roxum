import unittest
from unittest.mock import MagicMock, Mock, call, patch

from verify import check_bodyless_reuse, check_busy, check_limit, check_root, check_short_reuse, has_framing, read_keep_alives, read_through_final_chunk, wait_for_slot


BUSY = b"HTTP/1.1 503 Busy\r\nContent-Length: 0\r\n\r\n"
HEAD = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
END = b"0\r\n\r\n"
BODY = b"x" * (128 * 1024)


def chunk(data):
    return b"%x\r\n" % len(data) + data + b"\r\n"


FULL = HEAD + chunk(BODY[:65536]) + chunk(BODY[65536:]) + END


def packets(data):
    for start in range(0, len(data), 65536):
        yield data[start:start + 65536]


class RecoveryTests(unittest.TestCase):
    def run_long_stream_check(self, root, worker):
        with (patch("verify.subprocess.Popen"), patch("verify.read_port", return_value=1234),
              patch("verify.ready_workers", side_effect=[[7], [worker]]),
              patch("verify.socket.create_connection"),
              patch("verify.read_head", side_effect=[HEAD, BUSY, BUSY, BUSY]),
              patch("verify.request", side_effect=[root, b"HTTP/1.1 200 OK\r\n\r\n", BUSY, FULL, FULL])):
            check_limit("fixture")

    def test_long_stream_needs_the_same_worker_after_recovery(self):
        with self.assertRaisesRegex(RuntimeError, "worker restart hid /long"):
            self.run_long_stream_check(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok", 8)

    def test_at_limit_probe_requires_the_declared_body_length(self):
        for length in (1, 3):
            with self.subTest(length=length), self.assertRaisesRegex(RuntimeError, "GET / at the stream limit"):
                self.run_long_stream_check(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\nok" % length, 7)

    def test_slot_must_still_be_occupied_before_close(self):
        check_busy(BUSY)
        for response in (FULL, BUSY.replace(b"503", b"200"), BUSY[:-1]):
            with self.assertRaises(RuntimeError):
                check_busy(response)

    def test_only_complete_503_can_retry(self):
        for response in (b"", b"HTTP/1.1 500 Error\r\n\r\n", b"HTTP/1.1 503 Busy\r\n",
                         BUSY.replace(b"Length: 0", b"Length: 1"), HEAD + chunk(BODY), FULL + b"x",
                         FULL.replace(b"200 OK", b"500 Error"),
                         FULL.replace(b"Transfer-Encoding: chunked", b"Content-Length: 0"),
                         HEAD + END, b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"):
            with self.subTest(prefix=response[:50]), patch("verify.request", side_effect=[response, FULL]) as request:
                with self.assertRaises(RuntimeError):
                    wait_for_slot(1234, 1, "late")
                request.assert_called_once()

    def test_reuse_requires_both_complete_responses(self):
        ok = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"
        for first, following in ((HEAD + chunk(BODY[:65536]) + END, ok), (HEAD + END, ok),
                                 (FULL, ok.replace(b"200 OK", b"500 Error")),
                                 (FULL, ok.replace(b"Length: 2", b"Length: 3")),
                                 (FULL, ok[:-1]), (FULL, ok[:-2] + b"no"), (FULL, ok)):
            with self.subTest(first_size=len(first), following=following):
                client = Mock()
                client.recv.side_effect = [*packets(first[:-1]), first[-1:], following, b""]
                if first == FULL and following == ok:
                    check_short_reuse(client)
                else:
                    with self.assertRaises(RuntimeError):
                        check_short_reuse(client)
                self.assertEqual(client.sendall.call_count, int(first == FULL))

    def test_short_stream_content_and_length(self):
        for data in (BODY[:-1], BODY, BODY + b"x", BODY[:-1] + b"y"):
            with self.subTest(size=len(data), last=data[-1:]), patch("verify.request", return_value=HEAD + chunk(data) + END):
                if data == BODY:
                    wait_for_slot(1234, 1, "late")
                else:
                    with self.assertRaises(RuntimeError):
                        wait_for_slot(1234, 1, "late")


class FinalChunkTests(unittest.TestCase):
    def test_eof_before_final_chunk(self):
        for prefix in ([], [b"1\r\nx\r\n"], [b"0\r\n\r"]):
            with self.subTest(prefix=prefix):
                client = Mock()
                client.recv.side_effect = [*prefix, b""]
                with self.assertRaisesRegex(RuntimeError, "closed before the final chunk"):
                    read_through_final_chunk(client)

    def test_split_final_chunk_leaves_connection_open(self):
        client = Mock()
        client.recv.side_effect = [b"1\r\nx\r\n0\r\n\r", b"\n"]
        read_through_final_chunk(client)


class DeadlineTests(unittest.TestCase):
    def test_bodyless_reuse_requires_exact_length(self):
        for length in (1, 2, 3):
            following = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\nok" % length
            replies = [b"HTTP/1.1 %d OK" % status + fields + b"\r\n\r\n" + following
                       for status, fields in ((200, b""), (204, b""), (205, b"\r\nContent-Length: 0"), (304, b""))]
            with self.subTest(length=length), patch("verify.socket.create_connection"), patch("verify.read_to_close", side_effect=replies):
                if length == 2:
                    check_bodyless_reuse(1234)
                else:
                    with self.assertRaises(RuntimeError):
                        check_bodyless_reuse(1234)

    def test_framing_requires_exact_fields(self):
        chunked = b"transfer-encoding: chunked"
        for fields, expected in ((b"Content-Length: 1", b"content-length: 0"),
                                 (chunked, None), (b"X-" + chunked, chunked),
                                 (chunked + b"\r\nContent-Length: 0", chunked)):
            with self.subTest(fields=fields):
                self.assertFalse(has_framing(b"HTTP/1.1 200 OK\r\n" + fields, expected))

    def test_invalid_field_cannot_hide_framing(self):
        for field in (b"Broken", b"Bad Name: value", b" Content-Length: 1"):
            head = b"HTTP/1.1 200 OK\r\n" + field + b"\r\n"
            with self.subTest(field=field):
                with self.assertRaises(RuntimeError):
                    check_root(head + b"Content-Length: 2\r\n\r\nok")
                client = Mock()
                client.recv.side_effect = [head + b"Transfer-Encoding: chunked\r\n\r\n" + chunk(b"a:\n:\n:\n"), b""]
                with self.assertRaises(RuntimeError):
                    read_keep_alives(client)

    def test_keep_alive_requires_success_and_complete_chunks(self):
        payload = chunk(b"a") + chunk(b":\n") * 3
        for wire in (HEAD.replace(b"200", b"500") + payload, HEAD + payload[:-1],
                     HEAD + payload[:-2] + b"xx", HEAD + payload.replace(b"a", b"b"),
                     HEAD + chunk(b"a") + chunk(b":\n") * 2 + END):
            client = Mock()
            client.recv.side_effect = [wire, b""]
            with self.subTest(wire=wire), self.assertRaises(RuntimeError):
                read_keep_alives(client)

    def test_third_keep_alive_must_arrive_before_the_deadline(self):
        for arrival in (1.499, 1.500, 1.501):
            with self.subTest(arrival=arrival), patch("verify.time.monotonic", return_value=0) as clock:
                client = Mock()

                def receive(size):
                    if clock.return_value == 0:
                        clock.return_value = 1
                        return HEAD + chunk(b"a") + chunk(b":\n") * 2 + chunk(b":\n")[:-1]
                    clock.return_value = arrival
                    return b"\n"

                client.recv.side_effect = receive
                if arrival < 1.5:
                    read_keep_alives(client)
                else:
                    with self.assertRaisesRegex(RuntimeError, "keep-alive"):
                        read_keep_alives(client)
                self.assertEqual(client.settimeout.call_args_list, [call(1.5), call(0.5)])

    def test_slot_deadline_includes_the_last_read(self):
        for limit in (1, 5):
            for elapsed in (limit - 0.001, limit, limit + 0.001):
                with self.subTest(limit=limit, elapsed=elapsed), patch("verify.time.monotonic", return_value=0) as clock:
                    client = MagicMock()
                    client.__enter__.return_value = client

                    def connect(address, timeout):
                        self.assertEqual(timeout, limit)
                        clock.return_value = 0.25
                        return client

                    def responses():
                        for packet in packets(FULL):
                            clock.return_value += 0.125
                            yield packet
                        clock.return_value = elapsed
                        yield b""

                    client.sendall.side_effect = lambda data: setattr(clock, "return_value", 0.5)
                    client.recv.side_effect = responses()
                    with patch("verify.socket.create_connection", connect):
                        if elapsed < limit:
                            wait_for_slot(1234, limit, "late response")
                        else:
                            with self.assertRaisesRegex(RuntimeError, "late response"):
                                wait_for_slot(1234, limit, "late response")
                    self.assertEqual(client.settimeout.call_args_list,
                                     [call(limit - t) for t in (0.25, 0.5, 0.625, 0.75, 0.875)])

    def test_retry_uses_the_original_deadline(self):
        for elapsed in (0.999, 1.000, 1.001):
            with (self.subTest(elapsed=elapsed),
                  patch("verify.time.monotonic", return_value=0) as clock,
                  patch("verify.time.sleep") as sleep,
                  patch("verify.socket.create_connection") as connect):
                def responses():
                    clock.return_value = 0.25
                    yield BUSY
                    yield b""
                    yield from packets(FULL)
                    clock.return_value = elapsed
                    yield b""

                def advance(seconds):
                    clock.return_value += seconds

                sleep.side_effect = advance
                connect.return_value.__enter__.return_value.recv.side_effect = responses()
                if elapsed < 1:
                    wait_for_slot(1234, 1, "late retry")
                else:
                    with self.assertRaisesRegex(RuntimeError, "late retry.*200 OK"):
                        wait_for_slot(1234, 1, "late retry")
                self.assertEqual(connect.call_count, 2)
                self.assertAlmostEqual(connect.call_args.kwargs["timeout"], 1 - 0.25 - 0.01)

    def test_retry_delay_cannot_extend_the_deadline(self):
        with (patch("verify.time.monotonic", return_value=0) as clock,
              patch("verify.time.sleep") as sleep,
              patch("verify.socket.create_connection") as connect):
            client = connect.return_value.__enter__.return_value
            client.recv.side_effect = [BUSY, b""]
            client.sendall.side_effect = lambda data: setattr(clock, "return_value", 0.995)
            sleep.side_effect = lambda seconds: setattr(clock, "return_value", 1)
            with self.assertRaisesRegex(RuntimeError, "no slot.*503 Busy"):
                wait_for_slot(1234, 1, "no slot")
            self.assertAlmostEqual(sleep.call_args.args[0], 0.005)
            connect.assert_called_once()


if __name__ == "__main__":
    unittest.main()
