"""Production worker HTTP/2 on TCP and Unix listeners."""
from contextlib import ExitStack
import collections
import http.client
import json
import pathlib
import os
import signal
import select
import socket
import subprocess
import sys
import tempfile
import time

from h2.settings import SettingCodes
from h2.config import H2Configuration
from h2.connection import H2Connection
from h2.events import DataReceived, TrailersReceived, ResponseReceived, StreamEnded, StreamReset, ConnectionTerminated
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'support'))
from roxum_process import await_contract_markers, read_port, stop, STOP_TIMEOUT_SECONDS
from startup import read_address
from permit import recovered
from incremental import verify_incremental
from half_close import verify_half_close
from duplex import verify_duplex, verify_http1


def verify_whole_limits(executable):
    # /metadata-limit sets four bytes. Only HTTP/1 can raise the server limit.
    for server_limit in (3, 4, 5):
        for http1 in (True, False):
            with tempfile.TemporaryDirectory(dir='/tmp') as directory, tempfile.TemporaryFile() as errors:
                config = pathlib.Path(directory) / 'config'
                config.mkdir()
                (config / 'local.toml').write_text(
                    f'http1 = {str(http1).lower()}\nbody_bytes = {server_limit}\n')
                process = subprocess.Popen([executable], cwd=directory, stdout=subprocess.PIPE,
                                           stderr=errors, text=True, start_new_session=True)
                try:
                    port = read_port(process)
                    for size in range(2, 7):
                        body = b'x' * size
                        expected = 200 if size <= 4 else 413
                        if http1:
                            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
                            try:
                                conn.request('POST', '/metadata-limit', body)
                                with conn.getresponse() as response:
                                    assert response.status == expected, (server_limit, size, response.status)
                                    data = response.read()
                                    if expected == 200:
                                        assert data == b'42|wrong-version|' + body, (server_limit, size, data)
                            finally:
                                conn.close()
                        else:
                            with socket.create_connection(('127.0.0.1', port), timeout=5) as sock:
                                client = H2Connection()
                                client.initiate_connection()
                                client.send_headers(1, [(':method', 'POST'), (':scheme', 'http'),
                                                        (':authority', 'localhost'), (':path', '/metadata-limit'),
                                                        ('content-length', str(size))])
                                client.send_data(1, body, end_stream=True)
                                sock.sendall(client.data_to_send())
                                status = None
                                data = bytearray()
                                terminal = None
                                while terminal is None:
                                    wire = sock.recv(65536)
                                    assert wire
                                    for event in client.receive_data(wire):
                                        if isinstance(event, ResponseReceived):
                                            status = int(dict(event.headers)[b':status'])
                                        if isinstance(event, DataReceived):
                                            data.extend(event.data)
                                        if isinstance(event, (StreamEnded, StreamReset)):
                                            terminal = event
                                if size > server_limit:
                                    assert status is None and isinstance(terminal, StreamReset) and terminal.error_code == 8
                                else:
                                    assert status == expected and isinstance(terminal, StreamEnded), (size, status, terminal)
                                    if expected == 200:
                                        assert data == b'42|h2|' + body, (server_limit, size, data)
                    assert stop(process) == 0
                finally:
                    stop(process)
                    process.stdout.close()


def verify_startup_timeout():
    # A valid address without a newline must not signal readiness while stdout stays open.
    for path, line in [('', '8080'), ('/tmp/http.sock', 'unix:/tmp/http.sock')]:
        script = "import select, sys; print(sys.argv[1], end='', flush=True); select.select([sys.stdin], [], [], 3)"
        with subprocess.Popen([sys.executable, '-c', script, line], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True) as process:
            try:
                assert select.select([process.stdout], [], [], 3)[0], 'missing partial address'
                try:
                    read_address(process, path, timeout=0.05)
                except RuntimeError as error:
                    assert 'within' in str(error), error
                else:
                    raise AssertionError('partial address accepted before readiness')
            finally:
                process.stdin.close()


def verify(executable, unix, debug=False):
    with tempfile.TemporaryDirectory(prefix='roxum-h2-', dir='/tmp') as directory:
        path = str(pathlib.Path(directory) / 'http.sock') if unix else ''
        config = pathlib.Path(directory) / 'config'
        config.mkdir()
        (config / 'local.toml').write_text('path = ' + json.dumps(path) + '\n')
        with tempfile.TemporaryFile(mode='w+') as errors, ExitStack() as sockets:
            process = subprocess.Popen([executable] + (["--debug"] if debug else []), cwd=directory, stdout=subprocess.PIPE,
                                       stderr=errors, text=True, start_new_session=True)
            try:
                address = read_address(process, path)
                with socket.socket(socket.AF_UNIX if unix else socket.AF_INET) as sock:
                    sock.settimeout(10)
                    sock.connect(address)
                    client = H2Connection(config=H2Configuration(client_side=True, header_encoding='utf-8'))
                    client.initiate_connection()
                    sock.sendall(client.data_to_send())
                    bodies = collections.defaultdict(bytes)
                    headers, ended, reset = {}, [], set()
                    raw_headers = {}
                    trailers = {}

                    def request(stream, route='/echo', body=b'', method='POST', end=True, request_id=None):
                        fields = [(':method', method), (':scheme', 'http'), (':authority', 'localhost'), (':path', route)]
                        if request_id:
                            fields.append(('x-request-id', request_id))
                        client.send_headers(stream, fields, end_stream=end and not body)
                        if body:
                            client.send_data(stream, body, end_stream=end)
                        sock.sendall(client.data_to_send())

                    def receive(wanted, rejected=frozenset(), deadline=None):
                        while not set(wanted).issubset(ended) or not set(rejected).issubset(reset):
                            if deadline is not None:
                                remaining = deadline - time.monotonic()
                                if remaining <= 0:
                                    raise TimeoutError('reset did not release permit')
                                sock.settimeout(remaining)
                            wire = sock.recv(65536)
                            assert wire, (wanted, ended, reset)
                            for event in client.receive_data(wire):
                                assert not isinstance(event, ConnectionTerminated), event
                                if isinstance(event, ResponseReceived):
                                    headers[event.stream_id] = dict(event.headers)
                                    raw_headers[event.stream_id] = event.headers
                                    dates = [v for k, v in event.headers if k == 'date']
                                    assert len(dates) == 1 and dates[0].endswith(' GMT'), event.headers
                                elif isinstance(event, DataReceived):
                                    bodies[event.stream_id] += event.data
                                    client.acknowledge_received_data(event.flow_controlled_length, event.stream_id)
                                elif isinstance(event, TrailersReceived):
                                    assert event.stream_id not in ended
                                    trailers[event.stream_id] = dict(event.headers)
                                elif isinstance(event, StreamEnded):
                                    ended.append(event.stream_id)
                                elif isinstance(event, StreamReset):
                                    reset.add(event.stream_id)
                            pending = client.data_to_send()
                            if pending:
                                sock.sendall(pending)

                    request(1, body=b'fragment-', end=False)
                    request(3, body=b'peer')
                    receive([3])
                    assert 1 not in ended
                    client.send_data(1, b'end', end_stream=True)
                    sock.sendall(client.data_to_send())
                    receive([1])
                    assert bodies[1] == b'42|h2|fragment-end'
                    assert bodies[3] == b'42|h2|peer'
                    await_contract_markers(errors, 2)
                    # Repeat past the per-connection stream-slot capacity.
                    for stream in range(5, 45, 2):
                        request(stream, body=str(stream).encode())
                        receive([stream])
                        assert bodies[stream] == b'42|h2|' + str(stream).encode()
                    request(45, '/reject')
                    request(47, '/invalid-response')
                    request(49, '/missing')
                    request(51, body=b'head', method='HEAD')
                    receive([45, 49, 51], [47])
                    assert headers[45][':status'] == '422'
                    assert headers[45]['date'] == 'Sun, 06 Nov 1994 08:49:37 GMT'
                    assert bodies[45] == b'rejected by Roc'
                    assert 47 not in headers and not bodies[47]
                    assert headers[49][':status'] == '404'
                    assert bodies[51] == b''
                    assert headers[51]['content-length'] == str(len(b'42|h2|head'))
                    request(53, '/sleep', b'detached')
                    request(55, body=b'other')
                    receive([53, 55])
                    assert bodies[53] == b'42|h2|detached'
                    assert bodies[55] == b'42|h2|other'
                    # Accepting the outbound connection proves the handler has
                    # acquired its permit. A competing probe before that point
                    # could acquire first and make the handler reject itself.
                    upstream = socket.socket()
                    upstream.settimeout(5)
                    upstream.bind(('127.0.0.1', 0))
                    upstream.listen()
                    try:
                        request(57, '/tcp-cancel', str(upstream.getsockname()[1]).encode())
                        borrowed, _ = upstream.accept()
                        sockets.enter_context(borrowed)
                    finally:
                        upstream.close()
                    borrowed.settimeout(5)
                    stream = 59
                    request(stream, '/permit')
                    receive([stream])
                    assert headers[stream][':status'] == '429'
                    client.reset_stream(57)
                    sock.sendall(client.data_to_send())
                    deadline = time.monotonic() + 5
                    while True:
                        stream += 2
                        request(stream, '/permit')
                        receive([stream], deadline=deadline)
                        assert time.monotonic() < deadline, 'reset did not release permit'
                        if recovered(headers[stream][':status'], bodies[stream], deadline):
                            break
                    sock.settimeout(10)
                    try:
                        assert borrowed.recv(1) == b'', 'reset did not close borrowed TCP'
                    finally:
                        borrowed.close()
                    # Each metadata rejection resets its own stream before Roc dispatch.
                    rejections = {
                        'unsupported-method': ('TRACE', '/echo', 'localhost'),
                        'invalid-target': ('GET', '/a/../b', 'localhost'),
                        'invalid-authority': ('GET', '/echo', 'localhost:abc'),
                    }
                    for request_id, (method, path_value, authority) in rejections.items():
                        stream += 2
                        client.send_headers(stream, [(':method', method), (':scheme', 'http'),
                            (':authority', authority), (':path', path_value), ('x-request-id', request_id)], end_stream=True)
                        sock.sendall(client.data_to_send())
                        receive([], [stream])
                        assert stream not in headers and not bodies[stream]
                    # A reset must leave this connection usable after cleanup.
                    stream += 2
                    request(stream, body=b'after reset')
                    receive([stream])
                    assert bodies[stream] == b'42|h2|after reset'
                    # Finite metadata follows the body; empty-body completion
                    # also emits a final HEADERS block. Invalid metadata and HEAD
                    # fail before a successful initial response is committed.
                    for route, method, expected in (
                        ('/trailers', 'GET', b'finite body'),
                        ('/empty-trailers', 'GET', b''),
                        ('/invalid-trailers', 'GET', None),
                        ('/trailers', 'HEAD', None),
                    ):
                        stream += 2
                        if route == '/empty-trailers':
                            client.update_settings({SettingCodes.INITIAL_WINDOW_SIZE: 0})
                        request(stream, route, method=method)
                        if expected is None:
                            receive([], [stream])
                            assert stream not in headers and not bodies[stream]
                        else:
                            receive([stream])
                            assert bodies[stream] == expected
                            assert trailers[stream] == {'grpc-status': '0'}
                            assert 'grpc-status' not in headers[stream]
                            assert 'content-length' not in headers[stream]
                        if route == '/empty-trailers':
                            client.update_settings({SettingCodes.INITIAL_WINDOW_SIZE: 65535})
                            sock.sendall(client.data_to_send())
                    # Repeated malformed connections race acceptor-side close
                    # against the shared readiness poller. Each peer must see
                    # EOF without another connection waking the poller first.
                    for _ in range(256):
                        with socket.socket(socket.AF_UNIX if unix else socket.AF_INET) as invalid:
                            invalid.settimeout(5)
                            invalid.connect(address)
                            invalid.sendall(b'GET / HTTP/1.1\r\nHost: localhost\r\n\r\n')
                            while invalid.recv(65536):
                                pass
                    # EOF of a different HTTP/2 connection also closes its
                    # borrowed TCP resource, while this connection stays live.
                    with socket.socket() as upstream:
                        upstream.settimeout(5)
                        upstream.bind(('127.0.0.1', 0))
                        upstream.listen()
                        with socket.socket(socket.AF_UNIX if unix else socket.AF_INET) as abandoned:
                            abandoned.settimeout(5)
                            abandoned.connect(address)
                            other = H2Connection()
                            other.initiate_connection()
                            other.send_headers(1, [(':method', 'POST'), (':scheme', 'http'),
                                (':authority', 'localhost'), (':path', '/tcp-cancel')])
                            other.send_data(1, str(upstream.getsockname()[1]).encode(), end_stream=True)
                            abandoned.sendall(other.data_to_send())
                            disconnected, _ = upstream.accept()
                            sockets.enter_context(disconnected)
                        disconnected.settimeout(5)
                        assert disconnected.recv(1) == b'', 'disconnect retained borrowed TCP'
                        disconnected.close()
                    # Configured finite body limit: nearest valid values and
                    # the first invalid size; a rejected stream leaves peers alive.
                    for size in (1023, 1024, 1025):
                        stream += 2
                        request(stream, body=b'x' * size, request_id=f'body-limit-{size}')
                        if size <= 1024:
                            receive([stream])
                            assert bodies[stream] == b'42|h2|' + b'x' * size
                        else:
                            receive([], [stream])
                    # An unfinished body times out without preventing a peer.
                    stream += 2
                    partial = stream
                    request(partial, body=b'partial', end=False)
                    stream += 2
                    request(stream, body=b'while partial')
                    receive([stream], [partial])
                    assert bodies[stream] == b'42|h2|while partial'
                    # Middleware can reject before EOF; late body/trailers must
                    # not become a connection error or reopen the execution.
                    for route, status in (('/metadata-reject', '403'), ('/missing', '404')):
                        stream += 2
                        early = stream
                        request(early, route, body=b'prefix', end=False)
                        receive([early])
                        assert headers[early][':status'] == status
                        client.send_data(early, b'suffix')
                        client.send_headers(early, [('x-late', 'discard')], end_stream=True)
                        stream += 2
                        request(stream, body=b'after early reply')
                        receive([stream])
                        assert bodies[stream] == b'42|h2|after early reply'
                    # An early response does not disable the input timeout.
                    stream += 2
                    early = stream
                    request(early, '/metadata-reject', end=False)
                    receive([early])
                    receive([], [early])
                    # Route limits can tighten the finite server cap. Whole and
                    # streamed adapters reject the first excess byte before EOF.
                    for route in ('/metadata-limit', '/metadata-stream', '/metadata-stream-default'):
                        cap = 5 if route == '/metadata-stream-default' else 4
                        for size in (cap - 1, cap, cap + 1):
                            stream += 2
                            request(stream, route, body=b'x' * size, end=size <= cap)
                            receive([stream])
                            assert headers[stream][':status'] == ('413' if size > cap else '200')
                            if size <= cap:
                                expected = (b'42|h2|' if route == '/metadata-limit' else b'') + b'x' * size
                                assert bodies[stream] == expected
                            else:
                                client.end_stream(stream)
                                sock.sendall(client.data_to_send())
                    # Incoming request IDs retain the existing host policy.
                    stream += 2
                    client.send_headers(stream, [(':method', 'GET'), (':scheme', 'http'),
                        (':authority', 'localhost'), (':path', '/id'), ('x-request-id', 'trusted-id')], end_stream=True)
                    sock.sendall(client.data_to_send())
                    receive([stream])
                    assert bodies[stream] == b'trusted-id'
                    for route, expected_count in (('/debug', 1), ('/debug-many', 16)):
                        stream += 2
                        request(stream, route)
                        receive([stream])
                        assert headers[stream][':status'] == '200'
                        values = [value for name, value in raw_headers[stream] if name == 'x-roxum-dbg']
                        assert len(values) == (expected_count if debug else 0), values
                        truncated = headers[stream].get('x-roxum-dbg-truncated')
                        assert truncated == ('5' if debug and route == '/debug-many' else None)
                    for route in ('/crash', '/decode-crash'):
                        stream += 2
                        request(stream, route)
                        receive([], [stream])
                        assert stream not in headers and stream not in trailers
                        stream += 2
                        request(stream, body=b'after crash')
                        receive([stream])
                        assert bodies[stream] == b'42|h2|after crash'
                    # HEADERS without END_HEADERS must expire even before
                    # the first HPACK field arrives (empty header block).
                    with socket.socket(socket.AF_UNIX if unix else socket.AF_INET) as unfinished:
                        unfinished.settimeout(5)
                        unfinished.connect(address)
                        partial_client = H2Connection()
                        partial_client.initiate_connection()
                        unfinished.sendall(partial_client.data_to_send() + bytes.fromhex('000000010000000001'))
                        while unfinished.recv(65536):
                            pass
                    # A stream with no receive credit expires independently;
                    # a bodyless peer still completes on that same connection.
                    with socket.socket(socket.AF_UNIX if unix else socket.AF_INET) as limited:
                        limited.settimeout(5)
                        limited.connect(address)
                        slow = H2Connection()
                        slow.initiate_connection()
                        slow.update_settings({SettingCodes.INITIAL_WINDOW_SIZE: 0})
                        for sid, method in ((1, 'GET'), (3, 'HEAD')):
                            slow.send_headers(sid, [(':method', method), (':scheme', 'http'),
                                (':authority', 'localhost'), (':path', '/echo'),
                                ('x-request-id', f'write-credit-{sid}')], end_stream=True)
                        limited.sendall(slow.data_to_send())
                        peer_done = False
                        reset_seen = False
                        while not reset_seen:
                            wire = limited.recv(65536)
                            assert wire, 'flow-control timeout closed the connection'
                            for event in slow.receive_data(wire):
                                assert not isinstance(event, ConnectionTerminated)
                                if isinstance(event, StreamEnded) and event.stream_id == 3:
                                    peer_done = True
                                if isinstance(event, StreamReset) and event.stream_id == 1:
                                    assert peer_done, 'blocked stream prevented peer progress'
                                    reset_seen = True
                            pending = slow.data_to_send()
                            if pending:
                                limited.sendall(pending)
                    # Drain begins with two admitted streams on the same connection.
                    # Each upstream accept proves admission; the handlers cannot
                    # finish their reads before data is supplied after GOAWAY.
                    # Strip GOAWAY before hyper-h2 decoding: its client state
                    # closes immediately, although lower streams may finish.
                    with socket.socket() as upstream:
                        upstream.settimeout(5)
                        upstream.bind(('127.0.0.1', 0))
                        upstream.listen()
                        draining = {}
                        for payload in (b'A', b'B'):
                            stream += 2
                            request(stream, '/tcp', str(upstream.getsockname()[1]).encode())
                            drained, _ = upstream.accept()
                            sockets.enter_context(drained)
                            draining[stream] = (drained, payload)
                    os.killpg(process.pid, signal.SIGTERM)
                    pending = b''
                    retained = b''
                    terminated = False
                    while True:
                        wire = sock.recv(65536)
                        if not wire:
                            break
                        pending += wire
                        while len(pending) >= 9:
                            length = int.from_bytes(pending[:3], 'big')
                            if len(pending) < 9 + length:
                                break
                            frame, pending = pending[:9 + length], pending[9 + length:]
                            if frame[3] == 7:
                                assert length >= 8
                                assert int.from_bytes(frame[9:13], 'big') & 0x7fffffff >= stream
                                assert int.from_bytes(frame[13:17], 'big') == 0
                                if not terminated:
                                    terminated = True
                                    for drained, payload in draining.values():
                                        drained.sendall(payload)
                            else:
                                retained += frame
                    assert terminated and not pending, 'missing or truncated GOAWAY'
                    drain_events = client.receive_data(retained)
                    assert not any(isinstance(event, StreamReset) for event in drain_events), drain_events
                    for sid, (drained, payload) in draining.items():
                        assert sum(isinstance(event, StreamEnded) and event.stream_id == sid for event in drain_events) == 1, (sid, drain_events)
                        response = next(event for event in drain_events if isinstance(event, ResponseReceived) and event.stream_id == sid)
                        assert dict(response.headers)[':status'] == '200'
                        assert b''.join(event.data for event in drain_events if isinstance(event, DataReceived) and event.stream_id == sid) == payload
                        drained.close()
                # SIGTERM was already sent to begin draining; wait without escalating.
                assert process.wait(timeout=STOP_TIMEOUT_SECONDS) == 0
                errors.seek(0)
                entries = [json.loads(line) for line in errors if line.startswith('{')]
                assert any(entry.get('request_id') == 'trusted-id' for entry in entries), entries
                for size in (1023, 1024, 1025):
                    matches = [e for e in entries if e.get('request_id') == f'body-limit-{size}']
                    expected = (200, 'handled', len(b'42|h2|') + size) if size <= 1024 else (0, 'too_large', 0)
                    assert [(e['status'], e['outcome'], e['body_bytes']) for e in matches] == [expected], matches
                assert sum(e['outcome'] == 'too_large' for e in entries) == 1
                for request_id in rejections:
                    rejected = [e for e in entries if e['request_id'] == request_id]
                    assert [(e['status'], e['outcome']) for e in rejected] == [(0, 'bad_request')], rejected
                # A rejected finite response keeps its status but contributes no body bytes.
                for route, status, outcome, size in (
                    ('/invalid-response', 204, 'encode_failed', 0),
                    ('/invalid-trailers', 200, 'encode_failed', 0),
                    ('/reject', 422, 'handled', len(bodies[45])),
                ):
                    matches = [entry for entry in entries if entry.get('route') == route]
                    assert [(e['status'], e['outcome'], e['body_bytes']) for e in matches] == [
                        (status, outcome, size)
                    ], matches
                # The engine accepted the GET body before the write timed out. HEAD has no body.
                for sid, outcome, size in ((1, 'timeout', len(b'42|h2|')), (3, 'handled', 0)):
                    matches = [entry for entry in entries if entry.get('request_id') == f'write-credit-{sid}']
                    assert [(e['status'], e['outcome'], e['body_bytes']) for e in matches] == [
                        (200, outcome, size)
                    ], matches
                for outcome in ('crashed', 'client_closed'):
                    assert any(entry.get('outcome') == outcome for entry in entries), (outcome, entries)
            except BaseException:
                stop(process)
                errors.seek(0)
                print(errors.read(), file=sys.stderr)
                raise
            finally:
                process.stdout.close()
    print('PASS production HTTP/2 ' + ('Unix' if unix else 'TCP') + (' debug' if debug else ' normal'))


def verify_early_reply_timeouts(executable, unix):
    with tempfile.TemporaryDirectory(prefix='roxum-h2-early-', dir='/tmp') as directory:
        path = str(pathlib.Path(directory) / 'http.sock') if unix else ''
        config = pathlib.Path(directory) / 'config'
        config.mkdir()
        (config / 'local.toml').write_text('path = ' + json.dumps(path) +
                                         '\nwrite_milliseconds = 1000\nbody_milliseconds = 3000\n')
        with tempfile.TemporaryFile(mode='w+') as errors:
            process = subprocess.Popen([executable], cwd=directory, stdout=subprocess.PIPE,
                                       stderr=errors, text=True, start_new_session=True)
            try:
                address = read_address(process, path)
                with socket.socket(socket.AF_UNIX if unix else socket.AF_INET) as sock:
                    sock.settimeout(5)
                    sock.connect(address)
                    client = H2Connection(config=H2Configuration(client_side=True, header_encoding='utf-8'))
                    client.initiate_connection()
                    ended, reset, headers, trailers = set(), set(), {}, {}
                    bodies = collections.defaultdict(bytes)

                    def receive():
                        wire = sock.recv(65536)
                        assert wire, 'connection closed while early input was open'
                        for event in client.receive_data(wire):
                            assert not isinstance(event, ConnectionTerminated), event
                            if isinstance(event, ResponseReceived):
                                headers[event.stream_id] = dict(event.headers)
                            elif isinstance(event, DataReceived):
                                bodies[event.stream_id] += event.data
                                client.acknowledge_received_data(event.flow_controlled_length, event.stream_id)
                            elif isinstance(event, TrailersReceived):
                                trailers[event.stream_id] = dict(event.headers)
                            elif isinstance(event, StreamEnded):
                                ended.add(event.stream_id)
                            elif isinstance(event, StreamReset):
                                reset.add(event.stream_id)
                        sock.sendall(client.data_to_send())

                    for sid, route in ((1, '/metadata-reject'), (3, '/metadata-reject-body'),
                                       (5, '/metadata-reject-trailers')):
                        client.send_headers(sid, [(':method', 'POST'), (':scheme', 'http'),
                                                  (':authority', 'localhost'), (':path', route)], end_stream=False)
                    sock.sendall(client.data_to_send())
                    while not {1, 3, 5}.issubset(ended):
                        receive()
                    assert all(headers[sid][':status'] == '403' for sid in (1, 3, 5))
                    assert bodies[1] == b'' and bodies[3] == bodies[5] == b'denied'
                    assert trailers[5] == {'x-result': 'done'}
                    # All three END_STREAM forms have reached the client. The
                    # shorter write timer must no longer reset these streams.
                    until = time.monotonic() + 1.25
                    while time.monotonic() < until:
                        if select.select([sock], [], [], max(0, until - time.monotonic()))[0]:
                            receive()
                        assert not reset, ('completed response kept its write timer', reset)
                    client.send_headers(7, [(':method', 'POST'), (':scheme', 'http'),
                                            (':authority', 'localhost'), (':path', '/echo')], end_stream=True)
                    sock.sendall(client.data_to_send())
                    while 7 not in ended:
                        receive()
                    assert headers[7][':status'] == '200' and bodies[7] == b'42|h2|'
                    # Leaving input open must still expire at the body deadline.
                    while not {1, 3, 5}.issubset(reset):
                        receive()
                    assert reset == {1, 3, 5}
                assert stop(process) == 0
                errors.seek(0)
                entries = [json.loads(line) for line in errors if line.startswith('{')]
                assert sum(entry.get('outcome') == 'timeout' for entry in entries) == 3, entries
                assert not any(entry.get('outcome') == 'crashed' for entry in entries), entries
            finally:
                stop(process)
                process.stdout.close()
    print('PASS early reply write completion and retained body timeout ' + ('Unix' if unix else 'TCP'))


def verify_execution_limit(executable, unix, request_limits=False, metadata=False):
    with tempfile.TemporaryDirectory(prefix='roxum-h2-limit-', dir='/tmp') as directory:
        path = str(pathlib.Path(directory) / 'http.sock') if unix else ''
        config = pathlib.Path(directory) / 'config'
        config.mkdir()
        (config / 'local.toml').write_text('path = ' + json.dumps(path) + '\n' + ('execution_milliseconds = 10000\nbody_bytes = 16385\n' if metadata else '' if request_limits else 'execution_milliseconds = 250\n'))
        with tempfile.TemporaryFile(mode='w+') as errors:
            process = subprocess.Popen([executable], cwd=directory, stdout=subprocess.PIPE,
                                       stderr=errors, text=True, start_new_session=True)
            try:
                address = read_address(process, path)
                with socket.socket(socket.AF_UNIX if unix else socket.AF_INET) as sock:
                    sock.settimeout(3)  # Less than the fixture's 10-second body/write limits.
                    sock.connect(address)
                    client = H2Connection(config=H2Configuration(client_side=True, header_encoding='utf-8'))
                    client.initiate_connection()
                    headers, bodies, ended, reset = {}, collections.defaultdict(bytes), set(), set()

                    def flush():
                        pending = client.data_to_send()
                        if pending:
                            sock.sendall(pending)

                    def request(stream, route, end=True, body=b''):
                        client.send_headers(stream, [(':method', 'POST' if metadata else 'GET'), (':scheme', 'http'),
                                                     (':authority', 'localhost'), (':path', route),
                                                     ('x-request-id', f'execution-limit-{stream}')], end_stream=end and not body)
                        if body:
                            client.send_data(stream, body, end_stream=end)
                        flush()

                    def receive(predicate, deadline=None):
                        if deadline is None:
                            deadline = time.monotonic() + 3
                        while not predicate():
                            sock.settimeout(max(.001, deadline - time.monotonic()))
                            wire = sock.recv(65536)
                            assert wire, 'deadline closed peer connection'
                            for event in client.receive_data(wire):
                                assert not isinstance(event, ConnectionTerminated), event
                                if isinstance(event, ResponseReceived):
                                    headers[event.stream_id] = dict(event.headers)
                                elif isinstance(event, DataReceived):
                                    bodies[event.stream_id] += event.data
                                    client.acknowledge_received_data(event.flow_controlled_length, event.stream_id)
                                elif isinstance(event, StreamEnded):
                                    ended.add(event.stream_id)
                                elif isinstance(event, StreamReset):
                                    reset.add(event.stream_id)
                            flush()
                            assert time.monotonic() < deadline, 'execution deadline made no progress'

                    if metadata:
                        # A held permit proves BeforeBody ran while input remains
                        # open. It also lets cancellation prove resource cleanup.
                        sid = 1
                        for action in ('complete', 'reset', 'deadline'):
                            pending = sid
                            route = '/metadata-deadline' if action == 'deadline' else '/metadata-wait'
                            with socket.socket() as notification:
                                notification.settimeout(3)
                                notification.bind(('127.0.0.1', 0))
                                notification.listen()
                                request(pending, route + '?' + str(notification.getsockname()[1]), end=False, body=b'a')
                                admitted, _ = notification.accept()
                                with admitted:
                                    admitted.settimeout(3)
                                    ready = b''
                                    while len(ready) < 5:
                                        chunk = admitted.recv(5 - len(ready))
                                        assert chunk, 'metadata notification closed early'
                                        ready += chunk
                                    assert ready == b'ready'
                            sid += 2
                            request(sid, '/permit')
                            receive(lambda: sid in ended)
                            assert headers[sid][':status'] == '429'
                            assert pending not in headers
                            if action == 'complete':
                                client.send_data(pending, b'bc', end_stream=True)
                                flush()
                                receive(lambda: pending in ended)
                                assert bodies[pending] == b'42|h2|abc'
                            elif action == 'reset':
                                client.reset_stream(pending)
                                flush()
                            else:
                                # The 3s receive bound is below the configured
                                # 10s input/server deadlines: only Roc can expire it.
                                receive(lambda: pending in reset)
                                assert pending not in headers
                            deadline = time.monotonic() + 3
                            for _ in range(30):
                                sid += 2
                                request(sid, '/permit')
                                receive(lambda: sid in ended, deadline)
                                if recovered(headers[sid][':status'], bodies[sid], deadline):
                                    break
                                time.sleep(.002)
                            else:
                                raise AssertionError('metadata body wait retained its permit')
                            sid += 2
                        request(sid, '/metadata-zero', end=False)
                        receive(lambda: sid in reset)
                        assert sid not in headers
                        # Repeated races between worker parking and input EOF,
                        # including an empty body and completion in the same read.
                        for payload in (b'', b'x', b'xy') * 8:
                            sid += 2
                            request(sid, '/echo', end=False)
                            client.send_data(sid, payload, end_stream=True)
                            flush()
                            receive(lambda: sid in ended)
                            assert bodies[sid] == b'42|h2|' + payload
                        # Both whole-body OnChunk and streamed reads cross the
                        # 16 KiB part boundary with owned bytes preserved exactly.
                        for route in ('/metadata-chunks', '/metadata-stream-chunks'):
                            for size in (16383, 16384, 16385):
                                sid += 2
                                request(sid, route, end=False)
                                payload = b'a' * (size - 1) + b'z'
                                for offset in range(0, size, 16384):
                                    part = payload[offset:offset + 16384]
                                    receive(lambda: client.local_flow_control_window(sid) >= len(part))
                                    client.send_data(sid, part, end_stream=offset + len(part) == size)
                                    flush()
                                receive(lambda: sid in ended)
                                expected = (b'42|h2|' + payload.replace(b'a', b'A')) if route == '/metadata-chunks' else payload
                                assert bodies[sid] == expected
                        assert stop(process) == 0
                        errors.seek(0)
                        entries = [json.loads(line) for line in errors if line.startswith('{')]
                        assert not any(entry.get('outcome') == 'crashed' for entry in entries), entries
                        assert sum(entry.get('outcome') == 'timeout' for entry in entries) == 2, entries
                        print('PASS metadata dispatch, body resumption, cancellation and deadlines ' + ('Unix' if unix else 'TCP'))
                        return

                    if request_limits:
                        # Peer completion proves headers were processed before the body delay.
                        request(1, '/execution-elapsed', end=False)
                        request(3, '/echo')
                        receive(lambda: 3 in ended)
                        time.sleep(.08)
                        client.send_data(1, b'x', end_stream=True)
                        flush()
                        receive(lambda: 1 in ended)
                        assert headers[1][':status'] == '200'
                        assert int(bodies[1]) >= 50_000_000, bodies[1]
                        for stream, route in ((5, '/execution-zero'), (7, '/execution-stale')):
                            request(stream, route)
                            receive(lambda: stream in reset)
                            assert stream not in headers
                        request(9, '/decode-input')
                        receive(lambda: 9 in ended or 9 in reset)
                        assert 9 in ended and headers[9][':status'] == '200' and bodies[9] == b'/decode-input'
                        blocked = 11
                    else:
                        # Incomplete input expires before its crashing handler can run.
                        request(1, '/crash', end=False)
                        request(3, '/echo')
                        receive(lambda: 3 in ended and 1 in reset)
                        assert 1 not in headers and headers[3][':status'] == '200'
                        blocked = 5

                    # Accept proves the handler acquired its permit before probing expiry.
                    with socket.socket() as upstream:
                        upstream.settimeout(3)
                        upstream.bind(('127.0.0.1', 0))
                        upstream.listen()
                        request(blocked, '/execution-limit' if request_limits else '/tcp-cancel', body=str(upstream.getsockname()[1]).encode())
                        borrowed, _ = upstream.accept()
                        with borrowed:
                            borrowed.settimeout(3)
                            receive(lambda: blocked in reset)
                            assert blocked not in headers
                            assert borrowed.recv(1) == b'', 'expiry retained borrowed TCP'
                    # Wait for request cleanup, not just the protocol reset.
                    stream = blocked + 2
                    deadline = time.monotonic() + 3
                    while True:
                        request(stream, '/permit')
                        receive(lambda: stream in ended, deadline)
                        assert time.monotonic() < deadline, 'expired handler leaked its permit'
                        if recovered(headers[stream][':status'], bodies[stream], deadline):
                            break
                        time.sleep(min(.01, max(0, deadline - time.monotonic())))
                        stream += 2

                    expiry_responses = {}
                    if request_limits:
                        for route, status, body in (('/expiry-zero', '504', b'immediate'),
                                                    ('/expiry-invalid', '504', b'original'),
                                                    ('/expiry-replace', '503', b'replacement'),
                                                    ('/expiry-normal', '200', b'normal')):
                            stream += 2
                            request(stream, route)
                            receive(lambda: stream in ended or stream in reset)
                            assert stream not in reset, route
                            assert headers[stream][':status'] == status and bodies[stream] == body, route
                            expiry_responses[stream] = (int(status), len(body))
                        # Expired execution is cleaned up while its response waits for credit.
                        client.update_settings({SettingCodes.INITIAL_WINDOW_SIZE: 0})
                        flush()
                        stream += 2
                        request(stream, '/expiry-zero')
                        receive(lambda: stream in headers)
                        assert stream not in ended and not bodies[stream]
                        time.sleep(.3)
                        client.increment_flow_control_window(1024, stream_id=stream)
                        flush()
                        receive(lambda: stream in ended or stream in reset)
                        assert stream not in reset and bodies[stream] == b'immediate'
                        assert headers[stream][':status'] == '504'

                    if not request_limits:
                        stream += 2
                        request(stream, '/execution-cap')
                        receive(lambda: stream in reset)
                        assert stream not in headers
                        # Admission commits the response before its DATA is writable.
                        client.update_settings({SettingCodes.INITIAL_WINDOW_SIZE: 0})
                        flush()
                        stream += 2
                        request(stream, '/echo')
                        receive(lambda: stream in headers)
                        assert stream not in ended and not bodies[stream]
                        time.sleep(.4)  # Cross the 250ms execution cap after response admission.
                        client.increment_flow_control_window(1024, stream_id=stream)
                        flush()
                        receive(lambda: stream in ended or stream in reset)
                        assert stream not in reset and bodies[stream] == b'42|h2|'
                assert stop(process) == 0
                errors.seek(0)
                entries = [json.loads(line) for line in errors if line.startswith('{')]
                for sid, expected in expiry_responses.items():
                    matches = [e for e in entries if e.get('request_id') == f'execution-limit-{sid}']
                    assert [(e['status'], e['body_bytes']) for e in matches] == [expected], matches
                assert sum(entry.get('request_id') == f'execution-limit-{blocked}' and entry.get('outcome') == 'timeout'
                           for entry in entries) == 1, entries
                assert not any(entry.get('outcome') == 'crashed' for entry in entries), entries
            except BaseException:
                stop(process)
                errors.seek(0)
                print(errors.read(), file=sys.stderr)
                raise
            finally:
                process.stdout.close()
    print('PASS ' + ('request' if request_limits else 'configured') + ' HTTP/2 execution limit ' + ('Unix' if unix else 'TCP'))


def verify_timeout_config(executable):
    with tempfile.TemporaryDirectory(prefix='roxum-h2-config-', dir='/tmp') as directory:
        config = pathlib.Path(directory) / 'config'
        config.mkdir()
        # First invalid values immediately outside the accepted duration range.
        timeout_error = 'every Server.Timeouts value must be at least 1 millisecond and at most 18446744073709 milliseconds'
        for key, diagnostic in (
            ('execution_milliseconds', 'Server.ExecutionLimit.Milliseconds takes 1 to 18446744073709'),
            ('body_milliseconds', timeout_error),
            ('write_milliseconds', timeout_error),
        ):
            for value in (0, 18_446_744_073_710):
                (config / 'local.toml').write_text(f'{key} = {value}\n')
                process = subprocess.Popen([executable], cwd=directory, stdout=subprocess.PIPE,
                                           stderr=subprocess.PIPE, text=True, start_new_session=True)
                try:
                    stdout, stderr = process.communicate(timeout=10)
                    assert process.returncode != 0 and not stdout, (key, value, stdout, stderr)
                    assert diagnostic in stderr, (key, value, stderr)
                finally:
                    stop(process)
        # The setting must not impose an execution timeout on HTTP/1 handlers.
        (config / 'local.toml').write_text('execution_milliseconds = 1\nhttp1 = true\n')
        process = subprocess.Popen([executable], cwd=directory, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, start_new_session=True)
        try:
            port = read_port(process)
            for route, expected in (('/sleep', b'42|wrong-version|'), ('/execution-unavailable', b'unavailable'), ('/stream-finish-http1', b'unavailable')):
                with socket.create_connection(('127.0.0.1', port), timeout=5) as sock:
                    sock.sendall(f'GET {route} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n'.encode())
                    response = b''
                    while chunk := sock.recv(65536):
                        response += chunk
                assert response.startswith(b'HTTP/1.1 200 '), response
                assert expected in response, response
            assert stop(process) == 0
        finally:
            stop(process)
            process.stdout.close()
            process.stderr.close()
    print('PASS timeout startup validation and HTTP/1 execution limit isolation')


def verify_stream_output(executable, unix):
    with tempfile.TemporaryDirectory(prefix='roxum-h2-writer-', dir='/tmp') as directory:
        path = str(pathlib.Path(directory) / 'http.sock') if unix else ''
        config = pathlib.Path(directory) / 'config'
        config.mkdir()
        (config / 'local.toml').write_text('path = ' + json.dumps(path) + '\nwrite_milliseconds = 30000\nmaximum_streams = 2\n')
        with tempfile.TemporaryFile(mode='w+') as errors:
            process = subprocess.Popen([executable], cwd=directory, stdout=subprocess.PIPE,
                                       stderr=errors, text=True, start_new_session=True)
            try:
                address = read_address(process, path)
                with socket.socket(socket.AF_UNIX if unix else socket.AF_INET) as sock:
                    sock.settimeout(10)
                    sock.connect(address)
                    client = H2Connection(config=H2Configuration(client_side=True, header_encoding='utf-8'))
                    client.initiate_connection()
                    client.update_settings({SettingCodes.INITIAL_WINDOW_SIZE: 5})
                    bodies, headers, ended, reset = collections.defaultdict(bytes), {}, set(), set()
                    x_fields = {}
                    terminal_fields = {}
                    def flush():
                        sock.sendall(client.data_to_send())
                    wire_ids, logical_ids, attempt_ids = {}, {}, {}
                    def grant(sid, count):
                        client.increment_flow_control_window(count, stream_id=wire_ids[sid])
                    def reset_stream(sid):
                        client.reset_stream(wire_ids[sid])
                    def request(sid, route, method='GET'):
                        retry = method == 'GET' and sid != 5 and route in {
                            '/stream-output', '/stream-empty', '/stream-cancel', '/stream-keep-alive',
                            '/stream-expiry', '/stream-crash', '/stream-finish',
                            '/stream-finish-empty', '/stream-terminal-pending',
                            '/stream-terminal-expiry', '/stream-terminal-wins',
                        }
                        deadline = time.monotonic() + 5
                        attempts = attempt_ids.setdefault(sid, [])
                        while True:
                            assert time.monotonic() < deadline, 'writer quota was not released'
                            wire_id = client.get_next_available_stream_id()
                            wire_ids[sid] = wire_id
                            logical_ids[wire_id] = sid
                            request_id = f'writer-{sid}-attempt-{len(attempts)}'
                            attempts.append(request_id)
                            client.send_headers(wire_id, [(':method', method), (':scheme', 'http'),
                                                         (':authority', 'localhost'), (':path', route),
                                                         ('x-request-id', request_id)], end_stream=True)
                            flush()
                            if not retry:
                                return
                            until(lambda: sid in headers or sid in reset, deadline)
                            if headers.get(sid, {}).get(':status') != '503':
                                return
                            # END_STREAM is not a request-cleanup barrier. Drain
                            # only the temporary quota response before retrying.
                            until(lambda: sid in ended or sid in reset, deadline)
                            assert sid in ended and sid not in reset
                            assert not bodies[sid] and sid not in terminal_fields
                            del headers[sid]
                            ended.remove(sid)
                            time.sleep(min(.005, max(0, deadline - time.monotonic())))
                    def until(predicate, deadline=None):
                        if deadline is None:
                            deadline = time.monotonic() + 5
                        while not predicate():
                            sock.settimeout(max(.001, deadline - time.monotonic()))
                            wire = sock.recv(65536)
                            assert wire, 'unexpected EOF'
                            for event in client.receive_data(wire):
                                assert not isinstance(event, ConnectionTerminated), event
                                sid = logical_ids.get(getattr(event, "stream_id", 0))
                                if isinstance(event, ResponseReceived):
                                    x_fields[sid] = [v for k, v in event.headers if k == 'x']
                                    headers[sid] = dict(event.headers)
                                elif isinstance(event, DataReceived):
                                    bodies[sid] += event.data
                                    if event.flow_controlled_length:
                                        client.increment_flow_control_window(event.flow_controlled_length)
                                elif isinstance(event, TrailersReceived):
                                    assert sid not in terminal_fields
                                    terminal_fields[sid] = dict(event.headers)
                                elif isinstance(event, StreamEnded):
                                    ended.add(sid)
                                elif isinstance(event, StreamReset):
                                    reset.add(sid)
                            flush()
                            assert time.monotonic() < deadline
                    request(1, '/stream-output')
                    until(lambda: bodies[1] == b'first')
                    assert 1 not in ended and not reset
                    # The blocked writer releases its Roc thread and connection lock.
                    request(3, '/stream-output')
                    until(lambda: bodies[3] == b'first')
                    request(5, '/stream-empty')
                    until(lambda: 5 in ended)
                    assert headers[5][':status'] == '503' and bodies[5] == b''
                    request(7, '/echo')
                    grant(7, 64)
                    flush()
                    until(lambda: 7 in ended)
                    assert headers[1][':status'] == headers[3][':status'] == headers[7][':status'] == '200'
                    assert bodies[7] == b'42|h2|' and bodies[1] == bodies[3] == b'first'
                    grant(1, 70004)
                    flush()
                    until(lambda: 1 in ended)
                    assert bodies[1] == b'first' + b'x' * 70000 + b'last'
                    assert 'content-length' not in headers[1] and not reset
                    # Reset sleeping writers and recycle more than all 16 lease slots.
                    reset_stream(3)
                    flush()
                    for sid in range(9, 49, 2):
                        request(sid, '/stream-cancel')
                        until(lambda: bodies[sid] == b'first')
                        reset_stream(sid)
                        flush()
                    request(49, '/stream-empty')
                    until(lambda: 49 in ended)
                    assert bodies[49] == b'' and headers[49][':status'] == '200'
                    for sid, route in ((51, '/stream-expiry'), (53, '/stream-crash')):
                        request(sid, route)
                        until(lambda: sid in reset)
                        assert headers[sid][':status'] == '200'
                        assert bodies[sid] == b'first' and sid not in ended
                    request(55, '/stream-empty')
                    until(lambda: 55 in ended)
                    assert headers[55][':status'] == '200'
                    # Bodyless statuses and HEAD must skip the callback and keep
                    # matched route metadata through finite response completion.
                    for sid, route, method, status in (
                        (57, '/stream-no-content', 'GET', '204'),
                        (59, '/stream-reset-content', 'GET', '205'),
                        (61, '/stream-not-modified', 'GET', '304'),
                        (63, '/stream-output', 'HEAD', '200'),
                    ):
                        request(sid, route, method)
                        until(lambda: sid in ended)
                        assert headers[sid][':status'] == status and bodies[sid] == b''
                        assert sid not in reset
                    request(65, '/stream-keep-alive')
                    until(lambda: bodies[65] == b'data:')
                    # Hold stream credit across several heartbeat intervals mid-event.
                    time.sleep(.15)
                    event = b'data: ' + b'x' * 20000 + b'\n\n'
                    expected = event + b':\n\n' * 2
                    grant(65, len(expected) - 5)
                    flush()
                    until(lambda: len(bodies[65]) >= len(expected))
                    assert bodies[65] == expected and 65 not in ended
                    reset_stream(65)
                    flush()
                    request(67, '/stream-empty')
                    until(lambda: 67 in ended)
                    assert headers[67][':status'] == '200'
                    for sid, route in ((69, '/stream-finish'), (71, '/stream-finish-empty')):
                        request(sid, route)
                        until(lambda: sid in ended)
                        assert bodies[sid] == (b'first' if sid == 69 else b'')
                        assert terminal_fields[sid] == {'x-result': 'complete'}
                        assert sid not in reset
                    request(73, '/stream-terminal-pending')
                    until(lambda: bodies[73] == b'first')
                    request(75, '/stream-terminal-expiry')
                    until(lambda: 75 in ended)
                    assert terminal_fields[75] == {'x-result': 'expired'}
                    assert 73 not in ended and 73 not in reset
                    grant(73, 3)
                    flush()
                    until(lambda: 73 in ended)
                    assert bodies[73] == b'firstend'
                    assert terminal_fields[73] == {'x-result': 'expired'}
                    request(77, '/stream-terminal-wins')
                    until(lambda: bodies[77] == b'first')
                    request(79, '/stream-terminal-expiry')
                    until(lambda: 79 in ended)
                    request(81, '/permit')
                    until(lambda: 81 in ended)
                    assert headers[81][':status'] == '429'
                    grant(77, 3)
                    flush()
                    until(lambda: 77 in ended)
                    assert bodies[77] == b'firstend'
                    assert terminal_fields[77] == {'x-result': 'normal'}
                    released = False
                    deadline = time.monotonic() + 5
                    for sid in range(83, 123, 2):
                        request(sid, '/permit')
                        grant(sid, 64)
                        flush()
                        until(lambda: sid in ended, deadline)
                        if recovered(headers[sid][':status'], bodies[sid], deadline):
                            released = True
                            break
                    assert released, 'normal completion retained its permit'
                    # A reset while finish waits must abandon the callback and
                    # release its held permit, without returning StreamClosed.
                    request(125, '/stream-terminal-wins')
                    until(lambda: bodies[125] == b'first')
                    reset_stream(125)
                    flush()
                    released = False
                    deadline = time.monotonic() + 5
                    for sid in range(127, 167, 2):
                        request(sid, '/permit')
                        grant(sid, 64)
                        flush()
                        until(lambda: sid in ended, deadline)
                        if recovered(headers[sid][':status'], bodies[sid], deadline):
                            released = True
                            break
                    assert released, 'cancelled completion retained its permit'

                    # No synthetic length for unknown-size writers. :status costs 42
                    # and a one-byte field name costs another 33 before its value.
                    for unit, cap, values in [('count', 64, (63, 64, 65)),
                                              ('bytes', 16384, (16337, 16338, 16383, 16384, 16385))]:
                        for value in values:
                            sid = 20000 + value
                            request(sid, f'/stream-{unit}-{value}')
                            until(lambda: sid in ended or sid in reset)
                            if value <= cap:
                                assert sid in ended and bodies[sid] == b'ok', (unit, value)
                                assert headers[sid][':status'] == '200'
                                expected = ['a'] * value if unit == 'count' else ['a' * (value - 75)]
                                assert x_fields[sid] == expected, (unit, value)
                                assert 'content-length' not in headers[sid]
                            else:
                                assert sid in reset and sid not in headers

                assert stop(process) == 0
                errors.seek(0)
                diagnostic = errors.read()
                assert 'panic' not in diagnostic.lower(), diagnostic
                assert 'cancelled writer resumed application code' not in diagnostic, diagnostic
                assert 'expired streaming callback resumed' not in diagnostic, diagnostic
                assert 'bodyless writer callback ran' not in diagnostic, diagnostic
                assert 'expiry trailers resumed application code' not in diagnostic, diagnostic
                assert 'cancelled finish returned to application code' not in diagnostic, diagnostic
                for marker in ('invalid terminal fields accepted', 'repeated finish accepted', 'write after finish accepted', 'invalid expiry registration changed deadline', 'expiry trailers registered after headers'):
                    assert marker not in diagnostic, diagnostic
                entries = [json.loads(line) for line in diagnostic.splitlines() if line.startswith('{')]
                def entry_for(request_id):
                    matches = [entry for entry in entries if entry.get('request_id') == request_id]
                    assert len(matches) == 1, (request_id, matches)
                    return matches[0]

                for attempts in attempt_ids.values():
                    for rejected in attempts[:-1]:
                        entry = entry_for(rejected)
                        assert entry['status'] == 503 and entry['outcome'] == 'stream_limit', entry
                for sid, route, outcome in (
                    (73, '/stream-terminal-pending', 'timeout'),
                    (75, '/stream-terminal-expiry', 'timeout'),
                    (77, '/stream-terminal-wins', 'handled'),
                    (125, '/stream-terminal-wins', 'client_closed'),
                ):
                    entry = entry_for(attempt_ids[sid][-1])
                    assert (entry.get('route'), entry['outcome']) == (route, outcome), (sid, entry)

                for sid, route, status, method in (
                    (5, '/stream-empty', 503, 'GET'),
                    (57, '/stream-no-content', 204, 'GET'),
                    (59, '/stream-reset-content', 205, 'GET'),
                    (61, '/stream-not-modified', 304, 'GET'),
                    (63, '/stream-output', 200, 'HEAD'),
                ):
                    entry = entry_for(attempt_ids[sid][-1])
                    assert (entry.get('route'), entry['status'], entry['method']) == (route, status, method), (sid, entry)
            except BaseException:
                stop(process)
                errors.seek(0)
                print(errors.read(), file=sys.stderr)
                raise
            finally:
                stop(process)
                process.stdout.close()
    print('PASS production streaming writer: early DATA, credit waits, peer progress, reset and lease reuse')


def verify_large_stream_output(executable, unix):
    with tempfile.TemporaryDirectory(prefix='roxum-h2-large-', dir='/tmp') as directory:
        path = str(pathlib.Path(directory) / 'http.sock') if unix else ''
        config = pathlib.Path(directory) / 'config'
        config.mkdir()
        (config / 'local.toml').write_text('path = ' + json.dumps(path) + '\nwrite_milliseconds = 30000\nmaximum_streams = 2\n')
        with tempfile.TemporaryFile(mode='w+') as errors:
            process = subprocess.Popen([executable], cwd=directory, stdout=subprocess.PIPE,
                                       stderr=errors, text=True, start_new_session=True)
            try:
                address = read_address(process, path)
                # A fresh process gives both socket-pressure writers their full quota.
                # Both writers have ample HTTP/2 credit; a small socket receive
                # buffer makes their multi-megabyte output wait on transport writes.
                with socket.socket(socket.AF_UNIX if unix else socket.AF_INET) as slow:
                    slow.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 64 * 1024)
                    slow.settimeout(10)
                    slow.connect(address)
                    streaming = H2Connection(config=H2Configuration(client_side=True, header_encoding='utf-8'))
                    streaming.initiate_connection()
                    streaming.update_settings({SettingCodes.INITIAL_WINDOW_SIZE: 16 * 1024 * 1024})
                    streaming.increment_flow_control_window(16 * 1024 * 1024)
                    for sid in (1, 3):
                        streaming.send_headers(sid, [(':method', 'GET'), (':scheme', 'http'),
                                                    (':authority', 'localhost'), (':path', '/stream-large')], end_stream=True)
                    slow.sendall(streaming.data_to_send())
                    started, finished, counts = set(), set(), collections.Counter()
                    def receive_large():
                        wire = slow.recv(65536)
                        assert wire
                        for event in streaming.receive_data(wire):
                            assert not isinstance(event, (StreamReset, ConnectionTerminated)), (event, dict(counts))
                            if isinstance(event, ResponseReceived):
                                assert dict(event.headers)[':status'] == '200'
                                started.add(event.stream_id)
                            elif isinstance(event, DataReceived):
                                assert event.data == b'x' * len(event.data)
                                counts[event.stream_id] += len(event.data)
                            elif isinstance(event, StreamEnded):
                                finished.add(event.stream_id)
                        pending = streaming.data_to_send()
                        if pending:
                            slow.sendall(pending)
                    # Stop reading at the first response: waiting for both
                    # headers could drain one writer before the other is scheduled.
                    while not started:
                        receive_large()
                    assert not finished
                    with socket.socket(socket.AF_UNIX if unix else socket.AF_INET) as peer:
                        peer.settimeout(2)
                        peer.connect(address)
                        independent = H2Connection(config=H2Configuration(client_side=True, header_encoding='utf-8'))
                        independent.initiate_connection()
                        independent.send_headers(1, [(':method', 'GET'), (':scheme', 'http'),
                                                     (':authority', 'localhost'), (':path', '/echo')], end_stream=True)
                        peer.sendall(independent.data_to_send())
                        peer_body, done = b'', False
                        while not done:
                            wire = peer.recv(65536)
                            assert wire
                            for event in independent.receive_data(wire):
                                assert not isinstance(event, (StreamReset, ConnectionTerminated)), event
                                if isinstance(event, ResponseReceived):
                                    assert dict(event.headers)[':status'] == '200'
                                elif isinstance(event, DataReceived):
                                    peer_body += event.data
                                elif isinstance(event, StreamEnded):
                                    done = True
                        assert peer_body == b'42|h2|'
                    slow.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024 * 1024)
                    while finished != {1, 3}:
                        receive_large()
                    assert counts == {1: 4 * 1024 * 1024, 3: 4 * 1024 * 1024}
                assert stop(process) == 0
                errors.seek(0)
                diagnostic = errors.read()
                assert 'panic' not in diagnostic.lower(), diagnostic
            except BaseException:
                stop(process)
                errors.seek(0)
                print(errors.read(), file=sys.stderr)
                raise
            finally:
                stop(process)
                process.stdout.close()
    print('PASS production streaming writer: socket pressure and independent connection progress')



def verify_completion_timeout(executable, unix):
    with tempfile.TemporaryDirectory(prefix='roxum-h2-finish-timeout-', dir='/tmp') as directory:
        path = str(pathlib.Path(directory) / 'http.sock') if unix else ''
        config = pathlib.Path(directory) / 'config'
        config.mkdir()
        metrics = str(pathlib.Path(directory) / 'metrics.sock')
        (config / 'local.toml').write_text(
            f'path = {json.dumps(path)}\nmetrics_path = {json.dumps(metrics)}\nwrite_milliseconds = 500\n')
        with tempfile.TemporaryFile(mode='w+') as errors:
            process = subprocess.Popen([executable], cwd=directory, stdout=subprocess.PIPE,
                                       stderr=errors, text=True, start_new_session=True)
            try:
                address = read_address(process, path)
                with socket.socket(socket.AF_UNIX if unix else socket.AF_INET) as sock:
                    sock.settimeout(5)
                    sock.connect(address)
                    client = H2Connection()
                    client.initiate_connection()
                    client.update_settings({SettingCodes.INITIAL_WINDOW_SIZE: 5})
                    def request(sid, route):
                        client.send_headers(sid, [(':method', 'GET'), (':scheme', 'http'),
                                                 (':authority', 'localhost'), (':path', route),
                                                 ('x-request-id', f'write-timeout-{sid}')], end_stream=True)
                        sock.sendall(client.data_to_send())
                    bodies, reset, ended = collections.defaultdict(bytes), set(), set()
                    def receive(predicate):
                        while not predicate():
                            wire = sock.recv(65536)
                            assert wire, 'write timeout closed an unrelated stream'
                            for event in client.receive_data(wire):
                                assert not isinstance(event, ConnectionTerminated)
                                if isinstance(event, DataReceived):
                                    bodies[event.stream_id] += event.data
                                elif isinstance(event, StreamReset):
                                    reset.add(event.stream_id)
                                elif isinstance(event, StreamEnded):
                                    ended.add(event.stream_id)
                            outgoing = client.data_to_send()
                            if outgoing:
                                sock.sendall(outgoing)
                    request(1, '/stream-terminal-wins')
                    receive(lambda: 1 in reset)
                    # The window admits only "first". The engine also accepted "end"
                    # before the write timed out, so both observers count eight bytes.
                    assert bodies[1] == b'first' and 1 not in ended
                    request(5, '/stream-keep-alive')
                    client.increment_flow_control_window(30000, stream_id=5)
                    sock.sendall(client.data_to_send())
                    stop_at = time.monotonic() + 5
                    def heartbeat_timeout():
                        assert time.monotonic() < stop_at, 'heartbeat extended the write deadline'
                        return 5 in reset
                    receive(heartbeat_timeout)
                    event = b'data: ' + b'x' * 20000 + b'\n\n'
                    assert bodies[5].startswith(event + b':\n\n') and 5 not in ended
                    request(7, '/echo')
                    client.increment_flow_control_window(64, stream_id=7)
                    sock.sendall(client.data_to_send())
                    receive(lambda: 7 in ended)
                    assert bodies[7] == b'42|h2|' and 7 not in reset
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as admin:
                    admin.settimeout(5)
                    admin.connect(metrics)
                    admin.sendall(b'GET /metrics HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n')
                    with http.client.HTTPResponse(admin) as response:
                        response.begin()
                        assert response.status == 200, response.status
                        samples = response.read().splitlines()
                counter = b'roxum_http_response_body_bytes_total{route="/stream-terminal-wins"} '
                values = [line[len(counter):] for line in samples if line.startswith(counter)]
                assert values == [b'8'], (counter, values)
                assert stop(process) == 0
                errors.seek(0)
                diagnostic = errors.read()
                assert 'cancelled finish returned' not in diagnostic and 'panic' not in diagnostic.lower(), diagnostic
                entries = [json.loads(line) for line in diagnostic.splitlines() if line.startswith('{')]
                for sid, outcome in ((1, 'timeout'), (5, 'timeout'), (7, 'handled')):
                    matches = [entry for entry in entries if entry.get('request_id') == f'write-timeout-{sid}']
                    assert len(matches) == 1 and matches[0]['status'] == 200 and matches[0]['outcome'] == outcome, (sid, matches)
                    if sid == 1:
                        assert matches[0]['body_bytes'] == 8, matches
            finally:
                stop(process)
                process.stdout.close()
    print('PASS write timeout after terminal selection ' + ('Unix' if unix else 'TCP'))


def verify_stream_shutdown(executable, unix, forced, route="/stream-terminal-wins", idle=False, disconnect=False):
    sse = route != "/stream-terminal-wins"
    expected = b"data: " + b"x" * 20000 + b"\n\n" if sse else b"firstend"
    window = len(expected) if idle else 5
    if route == "/stream-keep-alive":
        # Withhold the last two bytes of the first comment through GOAWAY.
        window = len(expected) + 1
        expected += b":\n\n"
    drain_ms = 250 if forced else 3000
    with tempfile.TemporaryDirectory(prefix='roxum-h2-finish-drain-', dir='/tmp') as directory:
        path = str(pathlib.Path(directory) / 'http.sock') if unix else ''
        config = pathlib.Path(directory) / 'config'
        config.mkdir()
        (config / 'local.toml').write_text('path = ' + json.dumps(path) + '\nwrite_milliseconds = 5000\ndrain_milliseconds = ' + str(drain_ms) + '\n')
        with tempfile.TemporaryFile(mode='w+') as errors:
            process = subprocess.Popen([executable], cwd=directory, stdout=subprocess.PIPE,
                                       stderr=errors, text=True, start_new_session=True)
            try:
                address = read_address(process, path)
                with socket.socket(socket.AF_UNIX if unix else socket.AF_INET) as sock:
                    sock.settimeout(8)
                    sock.connect(address)
                    client = H2Connection(config=H2Configuration(client_side=True, header_encoding='utf-8'))
                    client.initiate_connection()
                    client.update_settings({SettingCodes.INITIAL_WINDOW_SIZE: window})
                    client.send_headers(1, [(':method', 'GET'), (':scheme', 'http'),
                                           (':authority', 'localhost'), (':path', route)], end_stream=True)
                    sock.sendall(client.data_to_send())
                    pending, body, trailers = b'', b'', []
                    ended, reset, goaway = False, False, False
                    def consume(wire):
                        nonlocal pending, body, ended, reset, goaway
                        pending += wire
                        while len(pending) >= 9:
                            length = int.from_bytes(pending[:3], 'big')
                            if len(pending) < length + 9:
                                break
                            frame, pending = pending[:length + 9], pending[length + 9:]
                            if frame[3] == 7:
                                goaway = True
                                continue
                            for event in client.receive_data(frame):
                                if isinstance(event, DataReceived):
                                    body += event.data
                                elif isinstance(event, TrailersReceived):
                                    trailers.append(dict(event.headers))
                                elif isinstance(event, StreamEnded):
                                    ended = True
                                elif isinstance(event, StreamReset):
                                    reset = True
                        outgoing = client.data_to_send()
                        if outgoing:
                            sock.sendall(outgoing)
                    while len(body) < window:
                        wire = sock.recv(65536)
                        assert wire
                        consume(wire)
                    assert body == expected[:window]
                    started = time.monotonic()
                    os.killpg(process.pid, signal.SIGTERM)
                    while not goaway:
                        wire = sock.recv(65536)
                        assert wire
                        consume(wire)
                    if not idle:
                        assert not ended
                    if disconnect:
                        client.reset_stream(1)
                        sock.sendall(client.data_to_send())
                    elif not forced and not idle:
                        client.increment_flow_control_window(len(expected) - window, stream_id=1)
                        sock.sendall(client.data_to_send())
                    while True:
                        wire = sock.recv(65536)
                        if not wire:
                            break
                        consume(wire)
                    if forced:
                        elapsed = time.monotonic() - started
                        assert elapsed >= (drain_ms - 1) / 1000, (elapsed, drain_ms)
                    if forced or disconnect:
                        assert body == expected[:window] and not ended and not trailers
                    else:
                        assert body == expected and ended and not reset
                        assert trailers == ([{}] if sse else [{'x-result': 'normal'}]), trailers
                exit_status = process.wait(timeout=STOP_TIMEOUT_SECONDS)
                errors.seek(0)
                diagnostic = errors.read()
                assert exit_status == (1 if forced else 0), (exit_status, diagnostic)
                if sse and not forced:
                    entries = [json.loads(line) for line in diagnostic.splitlines() if line.startswith("{")]
                    assert [e["outcome"] for e in entries if e.get("route") == route] == ["client_closed" if disconnect else "drained"], diagnostic
                assert "drained writer resumed application code" not in diagnostic, diagnostic
                if forced:
                    assert "the drain timeout passed; 1 connections were cut" in diagnostic, diagnostic
                assert 'cancelled finish returned' not in diagnostic and 'panic' not in diagnostic.lower(), diagnostic
            finally:
                stop(process)
                process.stdout.close()
    scenario = 'disconnect' if disconnect else 'forced' if forced else 'idle' if idle else 'backpressure'
    print(f'PASS {route} shutdown ({scenario}) over {"Unix" if unix else "TCP"}')


if __name__ == '__main__':
    executable = str(pathlib.Path(sys.argv[1]).resolve())
    verify_startup_timeout()
    verify_whole_limits(executable)
    verify_http1(executable)
    verify_duplex(executable, False)
    verify_duplex(executable, True)
    verify_half_close(executable, False)
    verify_half_close(executable, True)
    verify_incremental(executable, False)
    verify_incremental(executable, True)
    verify_stream_output(executable, False)
    verify_stream_output(executable, True)
    verify_large_stream_output(executable, False)
    verify_large_stream_output(executable, True)
    for unix in (False, True):
        verify_completion_timeout(executable, unix)
        for forced in (False, True):
            verify_stream_shutdown(executable, unix, forced)
            verify_stream_shutdown(executable, unix, forced, route="/stream-drain")
        verify_stream_shutdown(executable, unix, False, route="/stream-keep-alive")
        verify_stream_shutdown(executable, unix, False, route="/stream-drain", idle=True)
        verify_stream_shutdown(executable, unix, False, route="/stream-drain", disconnect=True)
    verify(executable, False)
    verify(executable, True)
    verify(executable, False, True)
    verify(executable, True, True)

    verify_execution_limit(executable, False, metadata=True)
    verify_execution_limit(executable, True, metadata=True)
    verify_early_reply_timeouts(executable, False)
    verify_early_reply_timeouts(executable, True)
    verify_timeout_config(executable)
    verify_execution_limit(executable, False)
    verify_execution_limit(executable, True)
    verify_execution_limit(executable, False, request_limits=True)
    verify_execution_limit(executable, True, request_limits=True)
