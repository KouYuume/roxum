"""HTTP/1.1 probes that close the connection after observing the first status."""
import time


def remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError("HTTP status deadline expired")
    return seconds


def read_status(client, deadline):
    """Read one status line, discarding any bytes received after it."""
    data = bytearray()
    while len(data) < 8192:
        client.settimeout(remaining(deadline))
        part = client.recv(8192 - len(data))
        remaining(deadline)
        if not part:
            raise RuntimeError("connection closed before the HTTP status line ended")
        data.extend(part)
        end = data.find(b"\r\n")
        if end >= 0:
            line = data[:end]
            if b"\r" in line or b"\n" in line:
                raise RuntimeError(f"invalid HTTP status line ending: {line!r}")
            fields = line.split(b" ", 2)
            if len(fields) != 3 or fields[0] != b"HTTP/1.1" or len(fields[1]) != 3 or not fields[1].isdigit():
                raise RuntimeError(f"invalid HTTP status line: {line!r}")
            return int(fields[1])
    raise RuntimeError("HTTP status line exceeds 8192 bytes")
