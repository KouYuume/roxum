"""Exercise recovery deadlines without depending on scheduler timing."""
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

from h2.events import DataReceived, ResponseReceived, StreamEnded, TrailersReceived

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / path) for path in ('tests/grpc-streaming', 'tests/support', 'tests/grpc-unary', 'zig-out/grpc-streaming')]
import input_lifecycle
import pressure
import verify


class Clock:
    now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class RecoveryTests(unittest.TestCase):
    def test_duplex_observation_includes_last_echo(self):
        for elapsed in (4.999, 5, 5.001):
            with self.subTest(elapsed=elapsed), patch.object(verify, 'time', Clock()) as clock:
                def observe(timeout):
                    if clock.now < 4:
                        clock.sleep(2)
                        return 0
                    self.assertEqual(timeout, 1)
                    clock.now = elapsed
                    return 1

                if elapsed < 5:
                    verify.wait_for_observation(observe, 0)
                else:
                    with self.assertRaisesRegex(AssertionError, 'duplex input'):
                        verify.wait_for_observation(observe, 0)

    def test_echo_requires_http_success_one_status_and_expected_payload(self):
        for code, values, text in [
            ('200', ['0'], 'echo'), ('500', ['0'], 'echo'), ('200', [], 'echo'),
            ('200', ['13', '0'], 'echo'), ('200', ['0', '13'], 'echo'), ('200', ['0', '0'], 'echo'),
            ('200', ['0'], ''), ('200', ['0'], 'different'),
        ]:
            with self.subTest(code=code, values=values, text=text):
                data = input_lifecycle.envelope(pressure.messages.Update(sequence=42, text=text))
                sock = Mock()
                sock.gettimeout.return_value = 10
                peer = pressure.Peer(sock)
                peer.receive = Mock(return_value=[
                    ResponseReceived(stream_id=1, headers=[(':status', code)]),
                    DataReceived(stream_id=1, data=data, flow_controlled_length=len(data)),
                    TrailersReceived(stream_id=1, headers=[('grpc-status', v) for v in values]),
                    StreamEnded(stream_id=1),
                ])
                if code == '200' and values == ['0'] and text == 'echo':
                    peer.echo()
                else:
                    with self.assertRaises(AssertionError):
                        peer.echo()

    def test_submit_requires_http_success_and_terminal_status(self):
        for code, early in [('200', False), ('500', False), ('200', True)]:
            with self.subTest(code=code, early=early):
                client = Mock()
                status = [('grpc-status', '0')]
                headers = [(':status', code)] + (status if early else [])
                events = [ResponseReceived(stream_id=1, headers=headers)]
                if not early:
                    events.append(TrailersReceived(stream_id=1, headers=status))
                client.receive_data.return_value = events + [StreamEnded(stream_id=1)]
                if code == '200' and not early:
                    self.assertEqual(input_lifecycle.response(Mock(), client, '0'), b'')
                else:
                    with self.assertRaises(AssertionError):
                        input_lifecycle.response(Mock(), client, '0')

    def test_echo_deadline(self):
        for elapsed in (4.999, 5, 5.001):
            with self.subTest(elapsed=elapsed), patch.object(pressure, 'time', Clock()) as clock:
                sock = Mock()
                sock.gettimeout.return_value = 10
                peer = pressure.Peer(sock)
                def receive():
                    clock.now = elapsed
                    return [ResponseReceived(stream_id=1, headers=[(':status', '200')]),
                            DataReceived(stream_id=1, data=input_lifecycle.envelope(pressure.messages.Update(sequence=42, text='echo')), flow_controlled_length=13),
                            TrailersReceived(stream_id=1, headers=[('grpc-status', '0')]),
                            StreamEnded(stream_id=1)]
                peer.receive = receive
                if elapsed < 5:
                    peer.echo()
                else:
                    with self.assertRaisesRegex(AssertionError, 'Echo deadline'):
                        peer.echo()
                sock.settimeout.assert_called_with(10)

    def test_drain_checks_headers_before_first_ack(self):
        ack = input_lifecycle.envelope(pressure.messages.Update(sequence=1, text='ack'))
        for headers in [[(':status', '200')], [(':status', '500')],
                        [(':status', '200'), ('grpc-status', '13')]]:
            with self.subTest(headers=headers):
                client = Mock()
                client.receive_data.return_value = [
                    ResponseReceived(stream_id=1, headers=headers),
                    DataReceived(stream_id=1, data=ack, flow_controlled_length=len(ack)),
                ]
                if headers == [(':status', '200')]:
                    input_lifecycle.expect_ack(Mock(), client)
                else:
                    with self.assertRaises(AssertionError):
                        input_lifecycle.expect_ack(Mock(), client)

    def test_watch_rejects_status_before_stream_data(self):
        sock = Mock()
        sock.gettimeout.return_value = 10
        peer = pressure.Peer(sock)
        peer.receive = Mock(return_value=[
            ResponseReceived(stream_id=1, headers=[(':status', '200'), ('grpc-status', '0')])
        ])
        with self.assertRaises(AssertionError):
            peer.watch(1)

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
