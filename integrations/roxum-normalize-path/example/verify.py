#!/usr/bin/env python3
import http.client
import os
import signal
import subprocess
import sys
import pathlib

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3] / "tests" / "support"))
from roxum_process import expect_contract_marker, read_port, ready_workers  # noqa: E402


def request(server, port, method, target, status, body, contract_expected=True):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    connection.request(method, target, headers={"Connection": "close"})
    response = connection.getresponse()
    actual_body = response.read()
    connection.close()
    if response.status != status:
        raise RuntimeError(f"{method} {target}: unexpected status {response.status}")
    if actual_body != body:
        raise RuntimeError(f"{method} {target}: unexpected body {actual_body!r}")
    if contract_expected and os.environ.get("ROXUM_CONTRACT_ALLOC") == "1":
        expect_contract_marker(server)


def main():
    server = subprocess.Popen(
        [sys.argv[1]],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        port = read_port(server)
        ready_workers(server)
        request(server, port, "GET", "/", 200, b"root")
        request(server, port, "GET", "/users", 200, b"/users?")
        request(server, port, "GET", "/users/", 200, b"/users?")
        request(server, port, "GET", "/users/1/", 200, b"/users/1?")
        request(server, port, "GET", "/users/?page=2", 200, b"/users?page=2")
        request(server, port, "HEAD", "/users/", 200, b"")
        # Routing sees the normalized path, so the method check and the
        # missing-route response use it too.
        request(server, port, "POST", "/users/", 405, b"")
        request(server, port, "GET", "/missing/", 404, b"")
        # The host rejects `//` before Roc runs, so no request allocation happens.
        request(server, port, "GET", "//users", 400, b"", contract_expected=False)
        os.killpg(server.pid, signal.SIGTERM)
        if server.wait(timeout=6) != 0:
            raise RuntimeError(f"server shutdown returned {server.returncode}")
    finally:
        if server.poll() is None:
            os.killpg(server.pid, signal.SIGKILL)
            server.wait(timeout=6)


if __name__ == "__main__":
    main()
