"""Exercise recovery deadlines without depending on scheduler timing."""
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, Mock, patch

from h2.events import DataReceived, ResponseReceived, StreamEnded, StreamReset, TrailersReceived

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / path) for path in ('tests/grpc-streaming', 'tests/support', 'tests/grpc-unary', 'zig-out/grpc-streaming')]
from grpc_fields import check_rpc_fields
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
    def test_recovery_requires_a_fresh_idle_sample_before_deadline(self):
        for elapsed in (4.999, 5, 5.001):
            with self.subTest(elapsed=elapsed), patch.object(pressure, 'time', Clock()) as clock, \
                    patch.object(pressure.socket, 'socket'), patch.object(pressure.http.client, 'HTTPResponse') as response:
                sample = response.return_value.__enter__.return_value
                sample.status = 200

                def idle():
                    clock.now = elapsed
                    return b'roxum_requests_in_progress{worker="0"} 0\n'

                sample.read.side_effect = idle
                if elapsed < 5:
                    pressure.wait_for_requests('metrics', active=False)
                else:
                    with self.assertRaisesRegex(AssertionError, 'request gauge'):
                        pressure.wait_for_requests('metrics', active=False)

    def test_watch_expiry_requires_the_effective_deadline(self):
        for seconds in (1, 2):
            for elapsed in (seconds - .001, seconds, seconds + .001, seconds + .999):
                input_lifecycle.check_expiry(elapsed, seconds)
            # Reject early expiry, late delivery and grpcio's own five-second timeout.
            for elapsed in (seconds - .002, seconds + 1, seconds + 1.001, 5):
                with self.subTest(seconds=seconds, elapsed=elapsed), self.assertRaises(AssertionError):
                    input_lifecycle.check_expiry(elapsed, seconds)

    def test_watch_requires_one_reply_and_one_deadline_diagnostic(self):
        first = input_lifecycle.envelope(verify.messages.Update(sequence=0, text='item'))
        status = [('grpc-status', '4')]
        detail = [('grpc-message', 'deadline%20exceeded')]
        for body, fields, elapsed in [
            (first, status + detail, 2),
            (first, status + detail, 3),
            (first, [], 2),
            (first, status, 2),
            (first, status * 2 + detail, 2),
            (first, status + detail * 2, 2),
            (b'', status + detail, 2),
            (first * 2, status + detail, 2),
        ]:
            with self.subTest(size=len(body), fields=fields, elapsed=elapsed), patch.object(
                verify, 'time', Clock()
            ) as clock, patch.object(input_lifecycle, 'begin') as begin:
                transport = MagicMock()

                def receive(_wire):
                    clock.now = elapsed
                    return [ResponseReceived(stream_id=1, headers=[(':status', '200')]),
                            DataReceived(stream_id=1, data=body, flow_controlled_length=len(body)),
                            TrailersReceived(stream_id=1, headers=fields),
                            StreamEnded(stream_id=1)]

                begin.return_value.receive_data.side_effect = receive
                if body == first and fields == status + detail and elapsed == 2:
                    verify.verify_watch(transport, 'deadline', None, 2)
                else:
                    with self.assertRaises(AssertionError):
                        verify.verify_watch(transport, 'deadline', None, 2)

    def test_finite_status_must_appear_once_in_trailers(self):
        for convert in (str, str.encode):
            def fields(name, values):
                return [(convert(name), convert(value)) for value in values]
            ok = fields(':status', ['200'])
            success = fields('grpc-status', ['0'])
            check_rpc_fields(ok, success, convert('0'))
            for head, tail in [(ok, []), (ok, success * 2), (ok, fields('grpc-status', ['13', '0'])),
                               (ok + fields('grpc-status', ['13']), success), (fields(':status', ['500']), success)]:
                with self.assertRaises(AssertionError):
                    check_rpc_fields(head, tail, convert('0'))

    def test_forced_drain_waits_for_timeout(self):
        with self.assertRaises(AssertionError):
            input_lifecycle.check_forced_drain(1.998)
        for elapsed in (1.999, 2.0, 2.001):
            input_lifecycle.check_forced_drain(elapsed)

    def test_rss_requires_supervisor_and_every_initial_worker(self):
        rows = ['10 1 5', '11 10 2', '12 10 1']
        for missing in ([], [rows[0]], rows[1:], rows[:2], rows[:2] + ['12 1 1']):
            with self.subTest(rows=missing), patch.object(
                pressure.subprocess, 'check_output', return_value='\n'.join(missing)
            ):
                with self.assertRaisesRegex(RuntimeError, 'RSS'):
                    pressure.rss_tree(10, {11, 12})

    def test_rss_checks_each_process_before_summing_the_tree(self):
        for pid in (10, 11):
            for rss in (-1, 0, 1):
                # Include a descendant and an unrelated process in the same snapshot.
                rows = f'10 1 {rss if pid == 10 else 2}\n11 10 {rss if pid == 11 else 2}\n12 11 3\n13 1 8'
                with self.subTest(pid=pid, rss=rss), patch.object(pressure.subprocess, 'check_output', return_value=rows):
                    if rss > 0:
                        self.assertEqual(pressure.rss_tree(10, {11}), 6 * 1024)
                    else:
                        with self.assertRaisesRegex(RuntimeError, f'RSS for PID {pid}'):
                            pressure.rss_tree(10, {11})

    def test_duplex_observation_requires_one_new_message(self):
        verify.wait_for_observation(Mock(side_effect=[2, 3]), 2)
        for after in (0, 1, 4):
            with self.subTest(after=after), self.assertRaisesRegex(AssertionError, 'duplex input count'):
                verify.wait_for_observation(Mock(side_effect=[after]), 2)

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

    def test_stream_numbers_repeat_across_connections_but_request_ids_do_not(self):
        ids = []
        for _ in range(2):
            peer = pressure.Peer(Mock())
            with patch.object(peer.h2, 'send_headers', wraps=peer.h2.send_headers) as send:
                self.assertEqual(peer.begin('Echo', 42), 1)
                ids.append(dict(send.call_args.args[1])['x-request-id'])
        self.assertNotEqual(*ids)

    def test_reset_identifies_active_rpc_during_echo(self):
        for sid in (1, 3):
            with self.subTest(reset=sid):
                peer = pressure.Peer(Mock())
                peer.begin('Watch', 2)
                peer.h2.receive_data = Mock(return_value=[
                    ResponseReceived(stream_id=1, headers=[(':status', '200')]),
                    StreamReset(stream_id=sid, error_code=8, remote_reset=True),
                ])
                with self.assertRaises(AssertionError) as failure:
                    peer._echo(pressure.time.monotonic() + 5)
                text = str(failure.exception)
                self.assertIn(f"stream_id:{sid}", text)
                self.assertIn(f"pressure-{peer.connection_id}-{sid},", text)
                self.assertIn("1, 'Watch'", text)
                self.assertIn("3, 'Echo'", text)
                self.assertIn("(':status', '200')", text)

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

    def test_stream_deadline_diagnostic(self):
        for values in ([], ['other'], ['deadline%20exceeded'], ['deadline%20exceeded'] * 2):
            with self.subTest(values=values):
                client = Mock()
                trailers = [('grpc-status', '4')] + [('grpc-message', v) for v in values]
                client.receive_data.return_value = [
                    TrailersReceived(stream_id=1, headers=trailers), StreamEnded(stream_id=1)]
                if values == ['deadline%20exceeded']:
                    self.assertEqual(input_lifecycle.response(Mock(), client, '4', initial_received=True), b'')
                else:
                    with self.assertRaises(AssertionError):
                        input_lifecycle.response(Mock(), client, '4', initial_received=True)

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

    def test_first_message_alone_does_not_prove_a_producer_wait(self):
        peer = Mock()
        peer.watch.return_value = 1
        first = input_lifecycle.envelope(pressure.messages.Update(sequence=0, text='x' * 4096))
        peer.receive.return_value = [DataReceived(stream_id=1, data=first, flow_controlled_length=len(first))]
        clock = Clock()
        with patch.object(input_lifecycle, 'time', clock):
            with self.assertRaisesRegex(AssertionError, 'missing checkpoint'):
                pressure.Peer.wait_for_producer(peer, Mock(return_value=3), 4)
            self.assertEqual(pressure.Peer.wait_for_producer(peer, Mock(return_value=4), 4), 1)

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

    def test_chat_ack_and_echo_share_the_checkpoint_deadline(self):
        for ack_time, echo_time in ((19.999, 19.999), (20, None), (20.001, None), (19, 20)):
            with self.subTest(ack=ack_time, echo=echo_time), patch.object(input_lifecycle, 'time', Clock()) as clock:
                def ack():
                    clock.now = ack_time
                    return input_lifecycle.messages.Update(sequence=256, text='ack')

                def progress(timeout):
                    self.assertAlmostEqual(timeout, 20 - ack_time)
                    clock.now = echo_time
                    return 1

                call = Mock()
                call.__next__ = Mock(side_effect=ack)
                probe = Mock(side_effect=progress)
                if echo_time is not None and echo_time < 20:
                    input_lifecycle.await_marker(probe, 1, 20, ack=(call, 256))
                else:
                    with self.assertRaisesRegex(AssertionError, 'checkpoint'):
                        input_lifecycle.await_marker(probe, 1, 20, ack=(call, 256))
                self.assertEqual(probe.call_count, int(echo_time is not None))

    def test_chat_ack_wait_is_cancellable_and_disarms_the_timer(self):
        for stalled in (False, True):
            with self.subTest(stalled=stalled), patch.object(input_lifecycle, 'time', Clock()), patch.object(
                input_lifecycle.threading, 'Timer'
            ) as timer:
                call = Mock()
                probe = Mock(return_value=1)

                def ack():
                    timer.assert_called_once_with(20, call.cancel)
                    timer.return_value.start.assert_called_once_with()
                    timer.return_value.cancel.assert_not_called()
                    if stalled:
                        timer.call_args.args[1]()
                        raise input_lifecycle.grpc.RpcError()
                    return input_lifecycle.messages.Update(sequence=256, text='ack')

                call.__next__ = Mock(side_effect=ack)
                if stalled:
                    with self.assertRaises(input_lifecycle.grpc.RpcError):
                        input_lifecycle.await_marker(probe, 1, 20, ack=(call, 256))
                    call.cancel.assert_called_once_with()
                    probe.assert_not_called()
                else:
                    input_lifecycle.await_marker(probe, 1, 20, ack=(call, 256))
                    call.cancel.assert_not_called()
                    probe.assert_called_once()
                timer.return_value.cancel.assert_called_once_with()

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
