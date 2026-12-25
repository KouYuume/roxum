"""The echo fixture's GET / returns a fixed, empty response."""
import re
import socket
import time


def remaining(deadline):
    if deadline is None:
        return 2
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("worker recovery deadline expired")
    return left


def read_response(client, *, close=False, deadline=None):
    response = bytearray()
    while True:
        if deadline is not None:
            client.settimeout(remaining(deadline))
        part = client.recv(4096)
        if not part:
            break
        response.extend(part)
        if not close and b"\r\n\r\n" in response:
            break
    if deadline is not None:
        remaining(deadline)
    head, end, body = response.partition(b"\r\n\r\n")
    status, *fields = head.split(b"\r\n")
    fields = [field.lower() for field in fields]
    framing = [line for line in fields if line.startswith((b"content-length:", b"transfer-encoding:"))]
    if (not end or not re.fullmatch(rb"HTTP/1\.1 200 [\t\x20-\x7e\x80-\xff]*", status)
            or body or framing != [b"content-length: 0"]
            or any(not re.fullmatch(rb"[a-z0-9!#$%&'*+.^_`|~-]+:[\t\x20-\x7e\x80-\xff]*", field) for field in fields)):
        raise RuntimeError(f"unexpected response: {bytes(response[:64])!r}")


def request(port, deadline=None):
    with socket.create_connection(("127.0.0.1", port), timeout=remaining(deadline)) as client:
        if deadline is not None:
            client.settimeout(remaining(deadline))
        client.sendall(b"GET / HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        read_response(client, close=True, deadline=deadline)
