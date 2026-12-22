"""Exercise recovery deadlines without depending on scheduler timing."""
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

from h2.events import ResponseReceived, StreamEnded

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / path) for path in ('tests/support', 'tests/grpc-unary', 'zig-out/grpc-streaming')]
import input_lifecycle
import pressure


class Clock:
    now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class RecoveryTests(unittest.TestCase):
    def test_watch_deadline(self):
        for elapsed in (4.999, 5, 5.001):
            with self.subTest(elapsed=elapsed), patch.object(pressure, 'time', Clock()) as clock:
                sock = Mock()
                sock.gettimeout.return_value = 10
                peer = pressure.Peer(sock)
                events = [ResponseReceived(stream_id=1, headers=[(':status', '200')])]

                def receive():
                    clock.now = elapsed
                    return events

                peer.receive = receive
                if elapsed < 5:
                    self.assertEqual(peer.watch(1), 1)
                    self.assertEqual(peer.pending, events)
                else:
                    with self.assertRaisesRegex(AssertionError, 'writer quota'):
                        peer.watch(1)
                sock.settimeout.assert_called_with(10)

    def test_watch_retry_shares_deadline(self):
        with patch.object(pressure, 'time', Clock()) as clock:
            sock = Mock()
            sock.gettimeout.return_value = 10
            peer = pressure.Peer(sock)

            def responses():
                clock.now = 4
                yield [ResponseReceived(stream_id=1, headers=[(':status', '503')]),
                       StreamEnded(stream_id=1)]
                clock.now = 5
                yield [ResponseReceived(stream_id=3, headers=[(':status', '200')])]

            peer.receive = Mock(side_effect=responses())
            with self.assertRaisesRegex(AssertionError, 'writer quota'):
                peer.watch(1)
            self.assertEqual(peer.receive.call_count, 2)

    def test_marker_deadline(self):
        for seconds in (5, 20):
            for elapsed in (seconds - .001, seconds, seconds + .001):
                with self.subTest(elapsed=elapsed), patch.object(input_lifecycle, 'time', Clock()) as clock:
                    def progress(timeout=5):
                        self.assertEqual(timeout, 5)
                        clock.now = elapsed
                        return 1

                    if elapsed < seconds:
                        input_lifecycle.await_marker(progress, 1, seconds)
                    else:
                        with self.assertRaisesRegex(AssertionError, 'checkpoint'):
                            input_lifecycle.await_marker(progress, 1, seconds)

    def test_marker_retry_shares_deadline(self):
        with patch.object(input_lifecycle, 'time', Clock()) as clock:
            timeouts = []

            def progress(timeout=5):
                timeouts.append(timeout)
                clock.sleep(4.990)
                return len(timeouts) - 1

            with self.assertRaisesRegex(AssertionError, 'checkpoint'):
                input_lifecycle.await_marker(progress, 1, 5)
            self.assertEqual(len(timeouts), 2)
            self.assertAlmostEqual(timeouts[1], .005)


if __name__ == '__main__':
    unittest.main()
