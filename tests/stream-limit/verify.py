#!/usr/bin/env python3
"""Server.Limits.maximum_streams bounds the live streams in each worker.

The app allows one stream per worker process. With W workers, at most W
streams can be live at once, so of 4W stalled stream requests at least 3W
are answered 503, however the connections spread over the workers. Once the
streams end, new ones are served again.
"""
import pathlib
import re
import socket
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "tests" / "support"))
from roxum_process import check_contract_markers, read_port, ready_workers, stop  # noqa: E402

SHORT_BODY = b"x" * (128 * 1024)
WARNING = "the worker process already writes its maximum number of streams"


def read_head(client):
    data = bytearray()
    while b"\r\n\r\n" not in data:
        part = client.recv(4096)
        if not part:
            raise RuntimeError(f"connection closed before a response head: {bytes(data)!r}")
        data.extend(part)
    return bytes(data).split(b"\r\n\r\n", 1)[0]


def remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


def read_to_close(client, deadline=None):
    data = bytearray()
    while True:
        if deadline is not None:
            client.settimeout(remaining(deadline))
        part = client.recv(65536)
        if not part:
            return bytes(data)
        data.extend(part)


def request(port, method, path, deadline=None):
    timeout = 5 if deadline is None else remaining(deadline)
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as client:
        if deadline is not None:
            client.settimeout(remaining(deadline))
        client.sendall(f"{method} {path} HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n".encode())
        return read_to_close(client, deadline)


def has_framing(head, expected):
    fields = head.lower().split(b"\r\n")[1:]
    if any(not re.fullmatch(rb"[a-z0-9!#$%&'*+.^_`|~-]+:[\t\x20-\x7e\x80-\xff]*", field) for field in fields):
        return False
    framing = [field for field in fields if field.startswith((b"transfer-encoding:", b"content-length:"))]
    return framing == ([] if expected is None else [expected])


def check_chunks(response, expected, *, prefix=False):
    """Require complete chunks, stopping after the expected bytes on an open stream."""
    head, separator, body = response.partition(b"\r\n\r\n")
    if not separator and prefix:
        return False
    if not (separator and head.startswith(b"HTTP/1.1 200 ") and has_framing(head, b"transfer-encoding: chunked")):
        raise RuntimeError(f"unexpected stream response head: {head[:120]!r}")
    offset = written = 0
    while True:
        end = body.find(b"\r\n", offset)
        if end < 0 and prefix:
            return False
        if end < 0 or not re.fullmatch(rb"[0-9a-fA-F]{1,8}", body[offset:end]):
            raise RuntimeError(f"invalid or missing chunk size after {written} bytes")
        size = int(body[offset:end], 16)
        start = end + 2
        offset = start + size + 2
        if len(body) < offset and prefix:
            return False
        if body[start + size:offset] != b"\r\n":
            raise RuntimeError(f"incomplete chunk after {written} bytes")
        if size == 0:
            if written != len(expected) or offset != len(body):
                raise RuntimeError(f"unexpected terminator after {written} bytes")
            return True
        count = min(size, len(expected) - written) if prefix else size
        if body[start:start + count] != expected[written:written + count]:
            raise RuntimeError(f"unexpected stream data after {written} bytes")
        written += count
        if prefix and written == len(expected):
            return True


def check_busy(response):
    head, separator, body = response.partition(b"\r\n\r\n")
    if not (head.startswith(b"HTTP/1.1 503 ") and separator and not body and has_framing(head, b"content-length: 0")):
        raise RuntimeError(f"unexpected stream rejection: {response[:120]!r}")


def wait_for_slot(port, timeout, message, interval=0.01):
    deadline = time.monotonic() + timeout
    response = None
    try:
        while True:
            response = request(port, "GET", "/short", deadline)
            # The final read can complete after the socket became ready.
            left = remaining(deadline)
            if response.startswith(b"HTTP/1.1 503 "):
                check_busy(response)
                time.sleep(min(interval, left))
                continue
            check_chunks(response, SHORT_BODY)
            return
    except TimeoutError as error:
        if response is not None:
            message += f": {response[:40]!r}"
        raise RuntimeError(message) from error


def check_limit(executable):
    with tempfile.TemporaryFile() as stderr:
        server = subprocess.Popen(
            [executable],
            stdout=subprocess.PIPE,
            stderr=stderr,
            text=True,
            start_new_session=True,
        )
        stalled = []
        try:
            port = read_port(server)
            workers = set(ready_workers(server))
            worker_count = len(workers)

            for _ in range(worker_count * 4):
                client = socket.create_connection(("127.0.0.1", port), timeout=5)
                # A small receive buffer keeps the stream from draining.
                client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
                client.sendall(b"GET /long HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
                stalled.append(client)
            statuses = [read_head(client).split(b" ", 2)[1] for client in stalled]
            served = statuses.count(b"200")
            rejected = statuses.count(b"503")
            if served + rejected != len(statuses):
                raise RuntimeError(f"unexpected statuses: {statuses}")
            if not 1 <= served <= worker_count:
                raise RuntimeError(f"{served} streams live at once with {worker_count} workers allowing one each")

            # Responses that are not streams, and a stream answering HEAD,
            # need no stream slot.
            for method, path, expected in (("GET", "/", b"ok"), ("HEAD", "/long", b"")):
                response = request(port, method, path)
                head, separator, body = response.partition(b"\r\n\r\n")
                if (not separator or not head.startswith(b"HTTP/1.1 200 ") or body != expected
                        or not has_framing(head, b"content-length: 2" if method == "GET" else None)):
                    raise RuntimeError(f"{method} {path} at the stream limit: {response[:40]!r}")

            # Only a full set of workers guarantees that a fresh connection
            # reaches an occupied slot. This includes the single-worker fixture.
            if served == worker_count:
                check_busy(request(port, "GET", "/short"))
            for client in stalled:
                client.close()
            stalled.clear()

            # Closed streams give their slots back.
            for _ in range(worker_count * 2):
                wait_for_slot(port, 5, "stream slots did not come back", interval=0.1)
            if set(ready_workers(server)) != workers:
                raise RuntimeError("worker restart hid /long cancellation failure")

            if stop(server) != 0:
                raise RuntimeError(f"server shutdown returned {server.returncode}")
        finally:
            for client in stalled:
                client.close()
            if server.poll() is None:
                stop(server)
        stderr.seek(0)
        log = stderr.read().decode(errors="replace")
        if rejected and WARNING not in log:
            raise RuntimeError(f"no warning for the 503 answers: {log[-500:]!r}")


def check_root(response):
    head, separator, body = response.partition(b"\r\n\r\n")
    if not (separator and head.startswith(b"HTTP/1.1 200 ") and has_framing(head, b"content-length: 2") and body == b"ok"):
        raise RuntimeError(f"unexpected GET / response: {head[:80]!r}, {body[:40]!r}")


def check_bodyless_reuse(port):
    # The same writer aborts GET /error. Each bodyless response must skip it
    # and leave the next response immediately after the first header block.
    for method, path, status in (("HEAD", "/error", 200), ("GET", "/204", 204),
                                 ("GET", "/205", 205), ("GET", "/304", 304)):
        with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
            client.sendall((f"{method} {path} HTTP/1.1\r\nHost: x\r\n\r\n"
                            "GET / HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n").encode())
            head, _, following = read_to_close(client).partition(b"\r\n\r\n")
        assert head.startswith(f"HTTP/1.1 {status} ".encode()), head
        assert has_framing(head, b"content-length: 0" if status == 205 else None), head
        check_root(following)


def check_callback_error(executable):
    """A callback error after headers must not publish a successful terminator."""
    with tempfile.TemporaryFile() as stderr:
        server = subprocess.Popen([executable], stdout=subprocess.PIPE, stderr=stderr,
                                  text=True, start_new_session=True)
        try:
            port = read_port(server)
            workers = ready_workers(server)
            # The fixture uses Server's single-process default and one writer
            # slot. A leaked slot cannot be hidden by a second worker.
            assert len(workers) == 1
            check_bodyless_reuse(port)
            for _ in range(3):
                with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
                    client.sendall(b"GET /error HTTP/1.1\r\nHost: x\r\n\r\n")
                    response = read_to_close(client)
                head, body = response.split(b"\r\n\r\n", 1)
                assert head.startswith(b"HTTP/1.1 200 "), head
                assert has_framing(head, b"transfer-encoding: chunked"), head
                assert body == b"7\r\npartial\r\n", body
                # A successful writer immediately afterwards must acquire the
                # only slot and emit its normal terminal chunk.
                response = request(port, "GET", "/short")
                check_chunks(response, SHORT_BODY)
                assert ready_workers(server) == workers, "worker restart hid abort failure"
            if stop(server) != 0:
                raise RuntimeError("stream callback fixture failed to stop")
            # Four bodyless/reuse pairs and three callback-error/recovery pairs.
            stderr.seek(0)
            check_contract_markers(stderr.read().decode(errors="replace"), 4 * 2 + 3 * 2)
        finally:
            stop(server)
            server.stdout.close()


def check_zero_rejected(executable):
    result = subprocess.run([executable], capture_output=True, text=True, timeout=30)
    if result.returncode == 0:
        raise RuntimeError("a zero stream limit did not stop startup")
    if "Server.Limits.maximum_streams must be at least 1" not in result.stderr:
        raise RuntimeError(f"missing startup diagnostic: {result.stderr!r}")
    if result.stdout.strip():
        raise RuntimeError(f"a port was published: {result.stdout!r}")


def read_through_final_chunk(client):
    data = bytearray()
    while not data.endswith(b"0\r\n\r\n"):
        part = client.recv(65536)
        if not part:
            raise RuntimeError(f"connection closed before the final chunk after {len(data)} bytes")
        data.extend(part)
    return bytes(data)


def check_short_reuse(client):
    check_chunks(read_through_final_chunk(client), SHORT_BODY)
    client.sendall(b"GET / HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
    check_root(read_to_close(client))


def read_keep_alives(client):
    data = bytearray()
    deadline = time.monotonic() + 1.5
    try:
        while not check_chunks(data, b"a" + b":\n" * 3, prefix=True):
            client.settimeout(remaining(deadline))
            part = client.recv(4096)
            if not part:
                raise RuntimeError(f"connection closed before three keep-alives: {bytes(data)!r}")
            data.extend(part)
        remaining(deadline)
    except TimeoutError as error:
        raise RuntimeError(f"keep-alive bytes: {bytes(data)!r}") from error


def check_written_body_watch(executable):
    """While a handler writing its body waits: the host writes the
    keep-alive bytes when the body is quiet, a client that goes stops the
    handler at its wait, so its stream's place comes back at once rather
    than after the 10 s sleep, and a connection whose body had to wait to
    be written is read again (on Linux its registration was lost)."""
    server = subprocess.Popen([executable], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              text=True, start_new_session=True)
    try:
        port = read_port(server)
        workers = ready_workers(server)
        assert len(workers) == 1
        with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
            client.sendall(b"GET /sleepy HTTP/1.1\r\nHost: x\r\n\r\n")
            read_keep_alives(client)
            # An already finished stream cannot demonstrate cancellation.
            check_busy(request(port, "GET", "/short"))
        wait_for_slot(port, 1, "the stream's place did not come back when its client went")

        assert ready_workers(server) == workers, "worker restart hid cancellation failure"
        with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
            client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            client.sendall(b"GET /short HTTP/1.1\r\nHost: x\r\n\r\n")
            time.sleep(0.3)
            check_short_reuse(client)
        if stop(server) != 0:
            raise RuntimeError(f"server shutdown returned {server.returncode}")
    finally:
        if server.poll() is None:
            server.kill()
            server.wait(timeout=6)


def check_waiting_limit(executable):
    # Limit 1: 0 live streams is immediately below the boundary, 1 is at
    # it, and accepting a second would exceed it. The gate fixes the fiber
    # interleaving instead of relying on a sleep to create the race.
    with socket.create_server(("127.0.0.1", 0)) as gate, tempfile.TemporaryDirectory() as directory, tempfile.TemporaryFile() as stderr:
        gate.settimeout(10)
        config = pathlib.Path(directory) / "config"
        config.mkdir()
        (config / "local.toml").write_text(f"port = {gate.getsockname()[1]}\n")
        server = subprocess.Popen([executable], cwd=directory, stdout=subprocess.PIPE,
                                  stderr=stderr, text=True, start_new_session=True)
        clients, peers = [], []
        try:
            port = read_port(server)

            workers = ready_workers(server)
            if len(workers) != 1:
                raise RuntimeError(f"expected one worker, got {workers}")

            def waiting_request():
                client = socket.create_connection(("127.0.0.1", port), timeout=10)
                client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
                client.sendall(b"GET /wait HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
                clients.append(client)
                peer, _ = gate.accept()
                peers.append(peer)
                return client, peer

            first, a = waiting_request()
            second, b = waiting_request()
            a.sendall(b"x")
            b.sendall(b"x")
            statuses = [read_head(client).split(b" ", 2)[1] for client in (first, second)]
            if sorted(statuses) != [b"200", b"503"]:
                raise RuntimeError(f"stream limit after suspension: {statuses}")

            # Start at the full limit, then free the slot while the new
            # handler waits. Its acceptance must use the current count.
            third, c = waiting_request()
            first.close()
            second.close()
            wait_for_slot(port, 5, "stream slot was not released")
            c.sendall(b"x")
            if not read_head(third).startswith(b"HTTP/1.1 200 "):
                raise RuntimeError("a stream was rejected using the count before suspension")
            third.close()

            # A client that goes while the body waits for the gate:
            # the handler stops there, its gate connection closes, and the
            # stream's place comes back. The third stream gives its place
            # back once it sees its client gone, which may be after this.
            wait_for_slot(port, 5, "the third stream's place did not come back")
            client = socket.create_connection(("127.0.0.1", port), timeout=10)
            clients.append(client)
            client.sendall(b"GET /gate-stream HTTP/1.1\r\nHost: x\r\n\r\n")
            if not read_head(client).startswith(b"HTTP/1.1 200 "):
                raise RuntimeError("the gate stream did not start")
            peer, _ = gate.accept()
            peers.append(peer)
            client.close()
            peer.settimeout(2)
            if peer.recv(1) != b"":
                raise RuntimeError("the gate connection stayed open after the client went")
            wait_for_slot(port, 1, "the stream's place did not come back when its client went")
            if ready_workers(server) != workers:
                raise RuntimeError("worker restart hid gate stream cancellation failure")
        finally:
            for client in clients + peers:
                client.close()
            status = stop(server)
        if status != 0:
            raise RuntimeError(f"server shutdown returned {status}")


def main():
    check_callback_error(sys.argv[1])
    check_limit(sys.argv[1])
    check_written_body_watch(sys.argv[1])
    check_zero_rejected(sys.argv[2])
    check_waiting_limit(sys.argv[3])


if __name__ == "__main__":
    main()
