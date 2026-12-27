"""Independent duplex progress with bounded input/output and real Roc callbacks."""
import collections
import json
import pathlib
import socket
import subprocess
import tempfile
import time

from h2.config import H2Configuration
from h2.connection import H2Connection
from h2.events import DataReceived, ResponseReceived, StreamEnded, StreamReset, TrailersReceived
from h2.settings import SettingCodes
from roxum_process import DrainConnection, read_port, ready_workers, stop
from startup import read_address
from permit import recovered


def verify_duplex(executable, unix):
    with tempfile.TemporaryDirectory(prefix='roxum-h2-duplex-', dir='/tmp') as directory:
        path = str(pathlib.Path(directory) / 'http.sock') if unix else ''
        config = pathlib.Path(directory) / 'config'
        config.mkdir()
        (config / 'local.toml').write_text('path = ' + json.dumps(path) +
                                         '\nbody_milliseconds = 10000\nwrite_milliseconds = 10000\n')
        with tempfile.TemporaryFile(mode='w+') as errors:
            process = subprocess.Popen([executable], cwd=directory, stdout=subprocess.PIPE,
                                       stderr=errors, text=True, start_new_session=True)
            try:
                address = read_address(process, path)
                workers = ready_workers(process)
                with socket.socket(socket.AF_UNIX if unix else socket.AF_INET) as sock:
                    sock.settimeout(10)
                    sock.connect(address)
                    client = H2Connection(config=H2Configuration(client_side=True, header_encoding='utf-8'))
                    client.initiate_connection()
                    client.update_settings({SettingCodes.INITIAL_WINDOW_SIZE: 1024})
                    bodies, headers, trailers = collections.defaultdict(bytes), {}, {}
                    ended, resets = set(), set()
                    withheld = collections.Counter()
                    next_id = 1

                    def flush():
                        wire = client.data_to_send()
                        if wire:
                            sock.sendall(wire)

                    def request(route='/duplex', end=False):
                        nonlocal next_id
                        sid = next_id
                        next_id += 2
                        client.send_headers(sid, [(':method', 'POST'), (':scheme', 'http'),
                                                 (':authority', 'localhost'), (':path', route),
                                                 ('x-request-id', f'duplex-{sid}')], end_stream=end)
                        flush()
                        return sid

                    def receive(until, hold=None, deadline=None):
                        if deadline is None:
                            deadline = time.monotonic() + 10
                        while not until():
                            sock.settimeout(max(.001, deadline - time.monotonic()))
                            wire = sock.recv(65536)
                            assert wire, 'connection closed'
                            for event in client.receive_data(wire):
                                if isinstance(event, DataReceived):
                                    bodies[event.stream_id] += event.data
                                    if event.stream_id == hold:
                                        withheld[event.stream_id] += event.flow_controlled_length
                                    else:
                                        client.acknowledge_received_data(event.flow_controlled_length, event.stream_id)
                                elif isinstance(event, ResponseReceived):
                                    headers[event.stream_id] = dict(event.headers)
                                elif isinstance(event, TrailersReceived):
                                    assert event.stream_id not in trailers
                                    assert len(dict(event.headers)) == len(event.headers), event.headers
                                    trailers[event.stream_id] = dict(event.headers)
                                elif isinstance(event, StreamEnded):
                                    ended.add(event.stream_id)
                                elif isinstance(event, StreamReset):
                                    resets.add(event.stream_id)
                            flush()
                            assert time.monotonic() < deadline, 'duplex progress timeout'

                    def wait_for_permit():
                        deadline = time.monotonic() + 3
                        while True:
                            peer = request('/permit', end=True)
                            receive(lambda: peer in ended, deadline=deadline)
                            if recovered(headers[peer][':status'], bodies[peer], deadline):
                                sock.settimeout(10)
                                return

                    flush()
                    # Empty input, one chunk boundary, and a transfer larger than
                    # the initial connection window. The last case requires read
                    # wakes while output cannot accept its next chunk.
                    for length in (0, 16383, 16384, 16385, 131072):
                        sid = request(end=length == 0)
                        receive(lambda: len(bodies[sid]) == 1024, hold=sid)
                        assert headers[sid]['x-duplex'] == 'checked'
                        assert sid not in ended and sid not in resets
                        sent = 0
                        while sent < length:
                            receive(lambda: client.local_flow_control_window(sid) > 0, hold=sid)
                            count = min(length - sent, client.local_flow_control_window(sid),
                                        client.max_outbound_frame_size)
                            sent += count
                            client.send_data(sid, b'a' * count, end_stream=sent == length)
                            flush()
                        peer = request('/echo', end=True)
                        receive(lambda: peer in ended, hold=sid)
                        assert headers[peer][':status'] == '200'
                        assert sid not in ended and sid not in resets
                        client.acknowledge_received_data(withheld.pop(sid), sid)
                        flush()
                        receive(lambda: sid in ended)
                        assert bodies[sid] == b'x' * 32768
                        assert trailers[sid]['x-received'] == str(length)
                        assert sid not in resets
                        # Wait for cleanup, not merely terminal frame arrival.
                        wait_for_permit()
                    # Reset with both interests registered must release the permit
                    # and permit a new request on the same worker and connection.
                    sid = request()
                    receive(lambda: len(bodies[sid]) == 1024, hold=sid)
                    client.reset_stream(sid)
                    flush()
                    wait_for_permit()
                    # Checks rejecting chunks or EOF must reset, never publish a
                    # successful empty terminal. A body-limit failure is delivered
                    # to the callback, which can choose its own terminal fields.
                    for route, payload, rejected in (
                        ('/duplex-reject', b'a', True),
                        ('/duplex-reject-end', b'', True),
                        ('/duplex-limit', b'AAA', False),
                        ('/duplex-limit', b'AAAA', False),
                        ('/duplex-limit', b'AAAAA', False),
                    ):
                        sid = request(route)
                        receive(lambda: len(bodies[sid]) == 1024, hold=sid)
                        client.send_data(sid, payload, end_stream=True)
                        flush()
                        if rejected:
                            receive(lambda: sid in resets, hold=sid)
                            assert sid not in ended and sid not in trailers
                        else:
                            client.acknowledge_received_data(withheld.pop(sid), sid)
                            flush()
                            receive(lambda: sid in ended)
                            assert headers[sid][':status'] == '200' and sid not in resets
                            if len(payload) > 4:
                                assert bodies[sid] in (b'x' * 16384, b'x' * 32768)
                                assert set(trailers[sid]) == {'x-result', 'x-received'}
                                assert trailers[sid]['x-result'] == 'too-large'
                                # A prefix may reach the handler before the limit trips.
                                assert 0 <= int(trailers[sid]['x-received']) <= 4, trailers[sid]
                            else:
                                assert trailers[sid] == {'x-received': str(len(payload))}
                                assert bodies[sid] == b'x' * 32768
                        wait_for_permit()
                    assert ready_workers(process) == workers, 'worker restart hid failure'
                assert stop(process) == 0
                errors.seek(0)
                diagnostic = errors.read()
                assert 'panic' not in diagnostic.lower() and 'crash' not in diagnostic.lower(), diagnostic
                print('PASS duplex independent input/output, middleware, boundaries and cancellation ' +
                      ('Unix' if unix else 'TCP'))
            finally:
                stop(process)
                process.stdout.close()


def verify_http1(executable):
    import os
    import signal

    with tempfile.TemporaryDirectory(prefix='roxum-duplex-http1-', dir='/tmp') as directory:
        config = pathlib.Path(directory) / 'config'
        config.mkdir()
        (config / 'local.toml').write_text('http1 = true\n')
        with tempfile.TemporaryFile(mode='w+') as errors:
            process = subprocess.Popen([executable], cwd=directory, stdout=subprocess.PIPE,
                                       stderr=errors, text=True, start_new_session=True)
            try:
                endpoint = read_port(process)
                client = DrainConnection('127.0.0.1', endpoint, timeout=5)
                try:
                    client.request('POST', '/duplex', b'a')
                    response = client.getresponse()
                    assert response.status == 501
                    response.read()
                    response = client.stream('/stream-keep-alive', {'x-request-id': 'http1-drain'})
                    event = b'data: ' + b'x' * 20000 + b'\n\n'
                    assert response.read(len(event)) == event
                    assert response.read(6) == b':\n\n:\n\n'
                    os.killpg(process.pid, signal.SIGTERM)
                    # The chunked reader requires the final zero-length chunk.
                    remaining = response.read()
                    assert remaining == b':\n\n' * (len(remaining) // 3)
                finally:
                    client.close()
                assert process.wait(timeout=10) == 0
                errors.seek(0)
                diagnostic = errors.read()
                entries = [json.loads(line) for line in diagnostic.splitlines() if line.startswith('{')]
                assert [e['outcome'] for e in entries if e.get('request_id') == 'http1-drain'] == ['drained'], diagnostic
                assert 'crash' not in diagnostic.lower() and 'panic' not in diagnostic.lower(), diagnostic
                print('PASS HTTP/1 duplex rejection and SSE drain')
            finally:
                stop(process)
                process.stdout.close()
