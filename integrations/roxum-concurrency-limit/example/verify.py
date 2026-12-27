#!/usr/bin/env python3
"""roxum-concurrency-limit: a limit and the requests just under, at, and over it,
keys that share and keep apart, a full limiter, and a key that comes back however
its request ended, in one backend and allocator."""
import contextlib
import http.client
import pathlib
import socket
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3] / "tests" / "support"))
from http_status import read_status, remaining  # noqa: E402
from roxum_process import await_contract_markers, read_port, ready_workers, stop  # noqa: E402


def get(port, path, timeout=10):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    connection.request("GET", path)
    response = connection.getresponse()
    body = response.read()
    connection.close()
    return response.status, response.headers.get("retry-after"), body


def status(port, path):
    return get(port, path)[0]


def expect(port, path, wanted):
    actual = status(port, path)
    if actual != wanted:
        raise RuntimeError(f"{path}: {actual}, expected {wanted}")


def held(resources, port, *paths, recovery=None):
    """Acknowledge admission, then hold each key by withholding its body."""
    started = []
    deadline = time.monotonic() + (5 if recovery is not None else 10)
    for path in paths:
        while True:
            client = resources.enter_context(socket.create_connection(("127.0.0.1", port), timeout=remaining(deadline)))
            client.sendall(
                f"GET {path} HTTP/1.1\r\nHost: x\r\nContent-Length: 1\r\n"
                "Expect: 100-continue\r\nConnection: close\r\n\r\n".encode()
            )
            head = bytearray()
            while not head.endswith(b"\r\n\r\n"):
                client.settimeout(remaining(deadline))
                byte = client.recv(1)
                if not byte:
                    raise RuntimeError(f"{path}: disconnected before admission: {head!r}")
                head.extend(byte)
                if len(head) > 8192:
                    raise RuntimeError(f"{path}: oversized admission response")
            remaining(deadline)
            if recovery is not None and head.startswith(b"HTTP/1.1 503 "):
                fields = head.lower().split(b"\r\n")[1:]
                retry = [f for f in fields if f.startswith(b"retry-after:")]
                framing = [f for f in fields if f.startswith((b"content-length:", b"transfer-encoding:"))]
                if retry != [b"retry-after: 1"] or framing != [b"content-length: 0"]:
                    raise RuntimeError(f"{path}: unexpected rejection: {head!r}")
                client.settimeout(remaining(deadline))
                if client.recv(1):
                    raise RuntimeError(f"{path}: unexpected rejection body")
                client.close()
                recovery.append(path)
                time.sleep(min(.02, remaining(deadline)))
                continue
            if head != b"HTTP/1.1 100 Continue\r\n\r\n":
                raise RuntimeError(f"{path}: not admitted: {head!r}")
            # The admission budget ends before the handler runs.
            client.settimeout(10)
            break
        started.append(client)
    return started


def statuses(started):
    # Release every body before waiting for responses, keeping holders concurrent.
    for client in started:
        client.sendall(b"x")
    result = []
    for client in started:
        with http.client.HTTPResponse(client) as response:
            response.begin()
            response.read()
            result.append(response.status)
        client.close()
    return result


def main(executable):
    with tempfile.TemporaryFile() as diagnostics, subprocess.Popen(
        [executable], stdout=subprocess.PIPE, stderr=diagnostics, text=True, start_new_session=True
    ) as server:
        try:
            port = read_port(server)
            workers = ready_workers(server)
            assert len(workers) == 1
            with contextlib.ExitStack() as resources:
                retries = check_limit(resources, port)
                check_keys(resources, port)
                retries += check_full(resources, port)
                # Completed requests in check_limit, check_keys and check_full.
                # Each transient 503 also completes a request.
                await_contract_markers(diagnostics, 9 + 6 + 6 + retries)
                check_ends(port)
                assert ready_workers(server) == workers, "worker changed during stream recovery"
                check_held_count(port)
                assert ready_workers(server) == workers, "worker changed during key recovery"
        finally:
            status = stop(server)
        diagnostics.seek(0)
        check_ninth_key(diagnostics.read().decode(errors="replace"))
        if status != 0:
            raise RuntimeError(f"server exited with status {status}")


def check_ninth_key(log):
    # The ninth acquisition deliberately crashes. An unrelated crash also returns 500.
    crashes = [line for line in log.splitlines() if "GET /nine " in line]
    if len(crashes) != 1 or "Concurrency: a request holds at most 8 keys" not in crashes[0]:
        raise RuntimeError(f"missing ninth-key limit diagnostic: {crashes!r}")


def check_limit(resources, port):
    # Under the limit by one, at it, and over it, and the limit of 0.
    started = held(resources, port, "/three", "/three")
    expect(port, "/free", 200)
    third = held(resources, port, "/three")
    answer = get(port, "/three")
    if answer[:2] != (503, "1"):
        raise RuntimeError(f"/three over the limit: {answer}")
    if statuses(started + third) != [200, 200, 200]:
        raise RuntimeError("/three under its limit did not all pass")
    # And each one given back.
    retries = []
    if statuses(held(resources, port, "/three", "/three", "/three", recovery=retries)) != [200, 200, 200]:
        raise RuntimeError("/three did not come back")
    expect(port, "/none", 503)
    return len(retries)


def check_keys(resources, port):
    started = held(resources, port, "/shared-a")
    expect(port, "/shared-b", 503)
    other = held(resources, port, "/apart")
    if statuses(started + other) != [200, 200]:
        raise RuntimeError("a key held apart was refused")
    if statuses(held(resources, port, "/no-limit", "/no-limit", "/no-limit")) != [200, 200, 200]:
        raise RuntimeError("a request with no limit was limited")


def check_full(resources, port):
    # Two keys fit; a third does not, and Allow lets it through unlimited. An old
    # key can still be held, and a key that ended makes room.
    started = held(resources, port, "/key/a", "/key/b")
    expect(port, "/key/c", 503)
    allowed = held(resources, port, "/allow/c")
    more = held(resources, port, "/key/a")
    if statuses(started + allowed + more) != [200, 200, 200, 200]:
        raise RuntimeError("a key that fits was refused")
    return recover_reply(port, "/key/c", b"done")


def recover_reply(port, path, expected):
    deadline = time.monotonic() + 5
    retries = 0
    while True:
        answer = get(port, path, timeout=remaining(deadline))
        remaining(deadline)
        if answer == (200, None, expected):
            return retries
        if answer != (503, "1", b""):
            raise RuntimeError(f"unexpected {path} recovery response: {answer}")
        retries += 1
        time.sleep(min(.02, remaining(deadline)))


def check_ends(port):
    # The handler crashed.
    expect(port, "/crash", 500)
    expect(port, "/crash", 500)

    # Finishing a finite stream gives its key back, including on reuse.
    answer = get(port, "/stream")
    if answer != (200, None, b"firstsecond"):
        raise RuntimeError(f"/stream did not finish: {answer}")
    recover_reply(port, "/stream", b"firstsecond")

    # A running response producer holds its key until the client disconnects.
    request = b"GET /endless HTTP/1.1\r\nHost: x\r\n\r\n"
    with socket.create_connection(("127.0.0.1", port), timeout=10) as client:
        client.sendall(request)
        if read_status(client, time.monotonic() + 10) != 200:
            raise RuntimeError("/endless did not start")
        expect(port, "/endless", 503)

    wait_for_recovery(port, "/endless")


def read_eight(client, deadline):
    # This finite reply must finish within the recovery budget. The probe
    # requests Connection: close so EOF also delimits the last body byte.
    data = bytearray()
    while True:
        client.settimeout(remaining(deadline))
        part = client.recv(8192)
        remaining(deadline)
        if not part:
            break
        data.extend(part)
        if len(data) > 8192:
            raise RuntimeError("oversized /eight response")
    head, separator, body = data.partition(b"\r\n\r\n")
    fields = head.lower().split(b"\r\n")[1:]
    framing = [f for f in fields if f.startswith((b"content-length:", b"transfer-encoding:"))]
    if separator and head.startswith(b"HTTP/1.1 200 ") and framing == [b"content-length: 5"] and body == b"eight":
        return 200
    if separator and head.startswith(b"HTTP/1.1 503 ") and framing == [b"content-length: 0"] and not body:
        return 503
    raise RuntimeError(f"unexpected /eight response: {data[:160]!r}")


def wait_for_recovery(port, path):
    request = f"GET {path} HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n".encode()
    deadline = time.monotonic() + 5
    while True:
        with socket.create_connection(("127.0.0.1", port), timeout=remaining(deadline)) as client:
            client.settimeout(remaining(deadline))
            client.sendall(request)
            code = read_eight(client, deadline) if path == "/eight" else read_status(client, deadline)
        if code == 200:
            return
        if code != 503:
            raise RuntimeError(f"unexpected {path} recovery status: {code}")
        time.sleep(min(0.02, remaining(deadline)))


def check_held_count(port):
    # Start with unused keys so a previous holder cannot mask the ninth-key crash.
    expect(port, "/nine", 500)
    # Response arrival can precede release. Require all eight keys back after
    # the crash and again after each successful request.
    for _ in range(3):
        wait_for_recovery(port, "/eight")


if __name__ == "__main__":
    main(sys.argv[1])
