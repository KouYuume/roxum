import unittest
from unittest.mock import MagicMock, Mock, call, patch

from verify import read_keep_alives, read_through_final_chunk, wait_for_slot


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
    def test_third_keep_alive_must_arrive_before_the_deadline(self):
        for arrival in (1.499, 1.500, 1.501):
            with self.subTest(arrival=arrival), patch("verify.time.monotonic", return_value=0) as clock:
                client = Mock()

                def receive(size):
                    if clock.return_value == 0:
                        clock.return_value = 1
                        return b":\n:\n:"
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

                    def receive(size):
                        if clock.return_value == 0.5:
                            clock.return_value = 0.75
                            return b"HTTP/1.1 200 OK\r\n\r\n"
                        clock.return_value = elapsed
                        return b""

                    client.sendall.side_effect = lambda data: setattr(clock, "return_value", 0.5)
                    client.recv.side_effect = receive
                    with patch("verify.socket.create_connection", connect):
                        if elapsed < limit:
                            wait_for_slot(1234, limit, "late response")
                        else:
                            with self.assertRaisesRegex(RuntimeError, "late response"):
                                wait_for_slot(1234, limit, "late response")
                    self.assertEqual(client.settimeout.call_args_list,
                                     [call(limit - 0.25), call(limit - 0.5), call(limit - 0.75)])

    def test_retry_uses_the_original_deadline(self):
        for elapsed in (0.999, 1.000, 1.001):
            with (self.subTest(elapsed=elapsed),
                  patch("verify.time.monotonic", return_value=0) as clock,
                  patch("verify.time.sleep") as sleep,
                  patch("verify.socket.create_connection") as connect):
                def responses():
                    clock.return_value = 0.25
                    yield b"HTTP/1.1 503 Busy\r\n\r\n"
                    yield b""
                    yield b"HTTP/1.1 200 OK\r\n\r\n"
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
            client.recv.side_effect = [b"HTTP/1.1 503 Busy\r\n\r\n", b""]
            client.sendall.side_effect = lambda data: setattr(clock, "return_value", 0.995)
            sleep.side_effect = lambda seconds: setattr(clock, "return_value", 1)
            with self.assertRaisesRegex(RuntimeError, "no slot.*503 Busy"):
                wait_for_slot(1234, 1, "no slot")
            self.assertAlmostEqual(sleep.call_args.args[0], 0.005)
            connect.assert_called_once()


if __name__ == "__main__":
    unittest.main()
