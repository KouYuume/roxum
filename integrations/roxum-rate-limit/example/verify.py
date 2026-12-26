#!/usr/bin/env python3
"""roxum-rate-limit: limits from tags, counts across connections, a full counter,
and a window that ends, in one backend and allocator."""
import concurrent.futures
from contextlib import closing
import http.client
import pathlib
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3] / "tests" / "support"))
from roxum_process import check_contract_markers, read_port, stop  # noqa: E402

HOUR = 3600


def get(port, path):
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=10)) as connection:
        connection.request("GET", path)
        response = connection.getresponse()
        response.read()
        return response.status, response.headers.get("retry-after")


def check_limits(port):
    requests = 0

    def expect(path, *statuses):
        nonlocal requests
        results = [get(port, path) for _ in statuses]
        requests += len(results)
        actual = [status for status, _ in results]
        if actual != list(statuses):
            raise RuntimeError(f"{path}: {actual}, expected {list(statuses)}")
        return results[-1][1]

    expect("/free", *[200] * 10)

    # The limit, then 429 with the wait; 429s go on being counted.
    retry_after = expect("/limited", 200, 200, 200, 429, 429, 429)
    if retry_after is None or not 0 < int(retry_after) <= HOUR:
        raise RuntimeError(f"/limited: retry-after {retry_after!r}")

    # Another key on the same counter counts apart.
    expect("/other", 200, 429)

    # The first tag has room, but the second is already over its limit.
    expect("/two", 429)

    # Requests at once on any thread share the count.
    with concurrent.futures.ThreadPoolExecutor(16) as pool:
        statuses = list(pool.map(lambda _: get(port, "/full-reject?shared")[0], range(120)))
    requests += len(statuses)
    if statuses.count(200) != 100 or statuses.count(429) != 20:
        raise RuntimeError(f"shared count: {statuses.count(200)} ok, {statuses.count(429)} refused")

    # The counter holds 2 keys, and `shared` is one. A new key takes the other,
    # then a third is treated as the route says, and is not recorded.
    expect("/full-reject?second", 200)
    expect("/full-reject?third", 429, 429)
    expect("/full-allow?third", *[200] * 3)
    # A key already in goes on counting.
    expect("/full-allow?second", 200)

    # Failures only: a right password does not count, two wrong ones lock.
    expect("/login/right", 200, 200, 200)
    expect("/login/wrong", 401, 401, 429)
    expect("/login/right", 429)

    # A window that ends: over, then two windows later free again.
    expect("/short", 200, 200, 429)
    time.sleep(4.2)
    expect("/short", 200)
    return requests


def main(executable):
    with tempfile.TemporaryFile(mode="w+", errors="replace") as log, subprocess.Popen(
        [executable], stdout=subprocess.PIPE, stderr=log, text=True, start_new_session=True
    ) as server:
        try:
            requests = check_limits(read_port(server))
        finally:
            try:
                status = stop(server)
            finally:
                log.seek(0)
                output = log.read()
                for line in output.splitlines(keepends=True):
                    if line.rstrip("\r\n") != "roxum-contract-request-ok":
                        sys.stderr.write(line)
        if status != 0:
            raise RuntimeError(f"rate limit server exited with status {status}")
        check_contract_markers(output, requests)


if __name__ == "__main__":
    main(sys.argv[1])
    print("roxum-rate-limit: ok")
