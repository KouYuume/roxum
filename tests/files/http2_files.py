"""Exercise the file fixture over HTTP/2 with explicit flow control."""
import socket
import time

from roxum_process import await_contract_markers

from h2.config import H2Configuration
from h2.connection import H2Connection
from h2.events import DataReceived, ResponseReceived, StreamEnded, StreamReset, TrailersReceived
from h2.settings import SettingCodes


class FileClient:
    def __init__(self, sock):
        self.sent = 0
        self.sock = sock
        self.deadline = None
        self.client = H2Connection(config=H2Configuration(header_encoding="utf-8"))
        self.client.initiate_connection()
        self.sock.sendall(self.client.data_to_send())

    def remaining(self):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("file recovery deadline expired")
        return left

    def send(self, path, headers=None, method="GET"):
        stream = self.client.get_next_available_stream_id()
        fields = [(":method", method), (":scheme", "http"), (":authority", "localhost"), (":path", path)]
        fields.extend((k.lower(), v) for k, v in (headers or {}).items())
        self.client.send_headers(stream, fields, end_stream=True)
        self.sock.sendall(self.client.data_to_send())
        self.sent += 1
        return stream

    def receive(self):
        if self.deadline is not None:
            self.sock.settimeout(self.remaining())
        data = self.sock.recv(65536)
        if not data:
            raise RuntimeError("HTTP/2 connection closed during file response")
        return self.client.receive_data(data)

    def request(self, port, path, headers=None, method="GET"):
        return self.request_with_trailers(port, path, headers, method)[:3]

    def request_with_trailers(self, _port, path, headers=None, method="GET"):
        stream = self.send(path, headers, method)
        fields = {}
        trailers = []
        body = bytearray()
        while True:
            events = self.receive()
            ended = False
            for event in events:
                if getattr(event, "stream_id", None) != stream:
                    continue
                if isinstance(event, ResponseReceived):
                    for name in ("date", "etag", "last-modified", "location", "content-range"):
                        values = [v for k, v in event.headers if k == name]
                        if len(values) > 1:
                            raise RuntimeError(f"{method} {path}: repeated {name}: {values}")
                    fields = dict(event.headers)
                    if "vary" in fields:
                        fields["vary"] = ", ".join(v for k, v in event.headers if k == "vary")
                elif isinstance(event, TrailersReceived):
                    trailers.extend(event.headers)
                elif isinstance(event, DataReceived):
                    body.extend(event.data)
                    self.client.acknowledge_received_data(event.flow_controlled_length, stream)
                elif isinstance(event, StreamReset):
                    raise RuntimeError(f"reset on {method} {path}: {event.error_code}")
                elif isinstance(event, StreamEnded):
                    ended = True
            self.sock.sendall(self.client.data_to_send())
            if ended:
                return int(fields[":status"]), fields, bytes(body), trailers


def verify(port, public, check_http_features, transfer_sizes, log):
    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        peer = FileClient(sock)
        check_http_features(port, peer.request)
        for size in transfer_sizes:
            status, headers, body = peer.request(port, f"/files/boundary-{size}.bin")
            assert (status, headers["content-length"], body) == (
                200, str(size), (public / f"boundary-{size}.bin").read_bytes())
        status, headers, body = peer.request(port, "/files/a.txt", method="HEAD")
        assert (status, headers["content-length"], body) == (200, "5", b"")

        await_contract_markers(log, peer.sent)

        # Shrink the file after DATA begins but before the next 64 KiB read.
        # The partial response must reset without completing or closing its peer.
        shrinking = public / "shrinking.bin"
        with shrinking.open("wb") as file:
            file.truncate(256 * 1024)
        peer.client.update_settings({SettingCodes.INITIAL_WINDOW_SIZE: 16})
        stream = peer.send("/files/shrinking.bin")
        while not any(isinstance(e, DataReceived) and e.stream_id == stream and e.data for e in peer.receive()):
            pass
        with shrinking.open("wb"):
            pass
        peer.client.increment_flow_control_window(256 * 1024, stream)
        sock.sendall(peer.client.data_to_send())
        reset = False
        while not reset:
            for event in peer.receive():
                if getattr(event, "stream_id", None) != stream:
                    continue
                if isinstance(event, DataReceived):
                    peer.client.acknowledge_received_data(event.flow_controlled_length, stream)
                elif isinstance(event, StreamEnded):
                    raise RuntimeError("truncated file finished successfully")
                elif isinstance(event, StreamReset):
                    reset = True
            sock.sendall(peer.client.data_to_send())
        assert peer.request(port, "/quick")[::2] == (200, b"quick")


def verify_quota(port, worker, open_files):
    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        peer = FileClient(sock)
        # Establish the connection before counting the worker's descriptors.
        assert peer.request(port, "/quick")[::2] == (200, b"quick")
        baseline = open_files(worker)
        peer.client.update_settings({SettingCodes.INITIAL_WINDOW_SIZE: 1})
        blocked = peer.send("/files/big.bin")
        while not any(isinstance(e, DataReceived) and e.stream_id == blocked and e.data for e in peer.receive()):
            pass
        # The file owns the sole writer slot, but a finite peer can still finish.
        peer.client.update_settings({SettingCodes.INITIAL_WINDOW_SIZE: 16})
        assert peer.request(port, "/quick")[::2] == (200, b"quick")
        assert peer.request(port, "/files/a.txt")[0] == 503
        peer.client.reset_stream(blocked)
        sock.sendall(peer.client.data_to_send())

        peer.deadline = time.monotonic() + 5
        while True:
            sock.settimeout(peer.remaining())
            status, _, body = peer.request(port, "/files/a.txt")
            left = peer.remaining()
            if status != 503:
                assert (status, body) == (200, b"hello")
                break
            time.sleep(min(0.02, left))
        while True:
            count = open_files(worker)
            left = peer.remaining()
            if count <= baseline:
                break
            time.sleep(min(0.02, left))
