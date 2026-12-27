#!/usr/bin/env python3
"""M20a, M20b, M20c: the access log, the metrics, and the admin port.

Each response writes one JSON line on stderr, the ones the host answers
without running the app included:

- the app's answers name their route pattern (a nested one in full, the
  custom fallback as `fallback`, including replies from layers before and
  after the handler), status, body bytes (none for HEAD, every chunk of a stream), and
  queue wait
- a writer crash or disconnect preserves the completed chunks and route, and a
  drained gzip stream counts the compressed body through its trailer
- a 405, a malformed request (400), a crash (500), and a request refused
  after waiting past the queue timeout (503) name their outcome
- the path is written without its query, only with `JsonLinesWithPath`
- a draining worker writes every queued line before it exits
- `Off` writes none

With `Server.Metrics.Listen`, the supervisor answers `/live`, `/ready`, and
`/metrics` on the admin port:

- every response is counted by route, method, status, and outcome, with its
  duration, body bytes, and queue wait; an outbound pool's waits and leases
  are counted by origin; the worker's gauges are labeled by worker
- a worker killed with SIGKILL is counted as restarted, and the counts it
  made survive it
- `/ready` answers 503 while the server drains
- with `Server.Metrics.Off`, no admin port listens
"""
from contextlib import closing, contextmanager
import http.client
import json
import os
import pathlib
import re
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import zlib

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "tests" / "support"))
from roxum_process import DrainConnection, check_contract_markers, children, read_port, stop  # noqa: E402

MARKER = "roxum-contract-request-ok"
TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z")
GENERATED_ID = re.compile(r"[0-9a-f]{32}")
FIELDS = ["time", "method", "route", "path", "status", "outcome", "body_bytes", "duration_us", "queue_us", "pid",
          "request_id"]


def check(label, actual, expected):
    if actual != expected:
        raise RuntimeError(f"{label}: expected {expected!r}, got {actual!r}")


class DelayHandler(socketserver.StreamRequestHandler):
    """Answers a line `N` with `done` after N milliseconds."""

    def handle(self):
        try:
            for line in self.rfile:
                time.sleep(int(line) / 1000)
                self.wfile.write(b"done\n")
        except OSError:
            pass


@contextmanager
def delay_server():
    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), DelayHandler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        try:
            yield server.server_address[1]
        finally:
            server.shutdown()
            thread.join()


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@contextmanager
def running_server(executable, directory, access_log, queue_timeout_milliseconds=5000, metrics_port=0,
                   delay_port=1, write_timeout_milliseconds=30000):
    config = pathlib.Path(directory) / "config"
    config.mkdir(exist_ok=True)
    (config / "local.toml").write_text(
        f'access_log = "{access_log}"\nqueue_timeout_milliseconds = {queue_timeout_milliseconds}\n'
        f'write_timeout_milliseconds = {write_timeout_milliseconds}\n'
        f'metrics_port = {metrics_port}\ndelay_port = {delay_port}\n')
    with tempfile.TemporaryFile() as stderr:
        process = subprocess.Popen([executable], cwd=directory, stdout=subprocess.PIPE, stderr=stderr,
                                   text=True, start_new_session=True)
        with closing(process.stdout):
            try:
                yield Server(process, stderr)
            finally:
                # stop checks for an exited process before signaling its group.
                stop(process, timeout=15)


class Server:
    def __init__(self, process, stderr):
        self.process = process
        self.stderr = stderr
        self.port = read_port(process)

    def request(self, method, path):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            connection.request(method, path)
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def raw(self, data):
        """Sends bytes as they are and returns the status line."""
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as client:
            client.sendall(data)
            with client.makefile("rb") as response:
                return response.readline()

    def finish(self, signaled=False, *, completed=None):
        """Stops the server with SIGTERM, or waits for it when the test sent
        one (a second would stop it at once), and returns its access log
        lines, parsed, and the other lines of its stderr."""
        status = self.process.wait(timeout=15) if signaled else stop(self.process, timeout=15)
        self.stderr.seek(0)
        output = self.stderr.read().decode(errors="replace")
        if completed is not None:
            check_contract_markers(output, completed)
        text = output.splitlines()
        check("exit status", status, 0)
        lines, other = [], []
        for line in text:
            if line.startswith("{"):
                lines.append(json.loads(line))
            elif line != MARKER:
                other.append(line)
        for line in lines:
            check("field order", list(line), [field for field in FIELDS if field in line])
            if TIME.fullmatch(line["time"]) is None:
                raise RuntimeError(f"time is not RFC 3339 in UTC: {line!r}")
            if GENERATED_ID.fullmatch(line["request_id"]) is None:
                raise RuntimeError(f"request_id is not a generated ID: {line!r}")
            if not isinstance(line["duration_us"], int) or line["duration_us"] < 0:
                raise RuntimeError(f"duration_us is not a count of microseconds: {line!r}")
            check("pid", line["pid"], self.worker_pid(lines))
        return lines, other

    @staticmethod
    def worker_pid(lines):
        return lines[0]["pid"]


def summary(line):
    """The fields a case decides, without the ones that vary by run."""
    return {key: value for key, value in line.items() if key not in ("time", "duration_us", "pid", "request_id")}


def with_path(executable, directory):
    with running_server(executable, directory, "json_lines_with_path", queue_timeout_milliseconds=200) as server:
        check("route", server.request("GET", "/users/42?token=secret"), (200, b"user\n"))
        origin = f"http://127.0.0.1:{server.port}"
        check("absolute path", server.request("GET", origin + "/users/%7bid%7d?q=1"), (200, b"literal\n"))
        for suffix in ("", "?q=1"):
            check("implied root", server.request("GET", origin + suffix), (404, b"fallback\n"))
        check("HEAD", server.request("HEAD", "/users/42"), (200, b""))
        check("nested route", server.request("GET", "/api/acme/items/7"), (200, b"item\n"))
        check("error reply", server.request("GET", "/teapot"), (418, b"teapot\n"))
        check("fallback", server.request("GET", "/nowhere"), (404, b"fallback\n"))
        check("405", server.request("POST", "/users/42")[0], 405)
        check("stream", server.request("GET", "/stream"), (200, b"abcabc"))
        check("first layer rejection", server.request("GET", "/blocked/3"), (403, b""))
        check("replaced", server.request("GET", "/replaced"), (200, b"replaced\n"))
        check("crash", server.request("GET", origin + "/crash?token=secret")[0], 500)
        check("malformed", server.raw(b"BAD\r\n\r\n").split(b" ")[1], b"400")

        # Behind a request that holds the Roc thread for 1 s, a request queued
        # past the 200 ms queue timeout is answered 503 without running.
        busy_result = []
        busy = threading.Thread(target=lambda: busy_result.append(server.request("GET", "/busy/1000")))
        busy.start()
        time.sleep(0.2)
        check("queue timeout", server.request("GET", origin + "/users/1?token=secret")[0], 503)
        busy.join(timeout=30)
        check("busy", busy_result, [(200, b"busy\n")])

        lines, other = server.finish()
    crash, = [line for line in lines if line["outcome"] == "crashed"]
    check("crash diagnostic", other, [
        f"Roc crashed: pid={crash['pid']} GET /crash request_id={crash['request_id']}: observability test crash",
    ])

    def handled(method, route, path, status, body_bytes):
        return {"method": method, "route": route, "path": path, "status": status, "outcome": "handled",
                "body_bytes": body_bytes}

    expected = [
        handled("GET", "/users/{id}", "/users/42", 200, 5),
        handled("GET", "/users/%7Bid%7D", "/users/%7bid%7d", 200, 8),
        *[handled("GET", "fallback", "/", 404, 9)] * 2,
        handled("HEAD", "/users/{id}", "/users/42", 200, 0),
        handled("GET", "/api/{tenant}/items/{id}", "/api/acme/items/7", 200, 5),
        handled("GET", "/teapot", "/teapot", 418, 7),
        handled("GET", "fallback", "/nowhere", 404, 9),
        {"method": "POST", "path": "/users/42", "status": 405, "outcome": "handled", "body_bytes": 0},
        handled("GET", "/stream", "/stream", 200, 6),
        handled("GET", "/blocked/{id}", "/blocked/3", 403, 0),
        handled("GET", "/replaced", "/replaced", 200, 9),
        {"method": "GET", "path": "/crash", "status": 500, "outcome": "crashed", "body_bytes": 0},
        {"status": 400, "outcome": "bad_request", "body_bytes": 0},
        {"method": "GET", "path": "/users/1", "status": 503, "outcome": "queue_timeout", "body_bytes": 0},
        handled("GET", "/busy/{milliseconds}", "/busy/1000", 200, 5),
    ]
    # The queued request's line comes when the loop refuses it, before the
    # busy request ends; the rest come in the order they were sent.
    observed = [{key: value for key, value in summary(line).items() if key != "queue_us"} for line in lines]
    check("lines", observed, expected)

    # Every request the Roc thread took names its wait in the queue, the
    # malformed one too; the one the loop refused while it waited does not.
    for line in lines:
        check(f"queue_us of {summary(line)!r}", "queue_us" in line, line["outcome"] != "queue_timeout")
    if len({line["request_id"] for line in lines}) != len(lines):
        raise RuntimeError("request IDs were reused")


def without_path(executable, directory):
    with running_server(executable, directory, "json_lines") as server:
        check("route", server.request("GET", "/users/42"), (200, b"user\n"))
        lines, other = server.finish(completed=1)
    check("other stderr", other, [])
    check("lines", [summary(line) for line in lines],
          [{"method": "GET", "route": "/users/{id}", "status": 200, "outcome": "handled", "body_bytes": 5,
            "queue_us": lines[0].get("queue_us")}])
    if "queue_us" not in lines[0]:
        raise RuntimeError(f"queue_us missing: {lines[0]!r}")


def listening_ports(pid):
    """Only count TCP listeners held by this supervisor."""
    if sys.platform == "darwin":
        output = subprocess.check_output(
            ["lsof", "-nP", "-a", "-p", str(pid), "-iTCP", "-sTCP:LISTEN", "-Fn"], text=True)
        return sorted(int(line.rsplit(":", 1)[1]) for line in output.splitlines() if line.startswith("n"))
    proc = pathlib.Path(f"/proc/{pid}")
    sockets = set()
    for fd in (proc / "fd").iterdir():
        try:
            sockets.add(os.readlink(fd))
        except FileNotFoundError:
            continue
    ports = []
    for table in ("tcp", "tcp6"):
        path = proc / "net" / table
        if table == "tcp6" and not path.exists():
            continue
        for row in path.read_text().splitlines()[1:]:
            fields = row.split()
            if fields[3] == "0A" and f"socket:[{fields[9]}]" in sockets:
                ports.append(int(fields[1].split(":")[1], 16))
    return sorted(ports)


def off(executable, directory):
    with running_server(executable, directory, "off") as server:
        check("route", server.request("GET", "/users/42"), (200, b"user\n"))
        check("metrics off listeners", listening_ports(server.process.pid), [server.port])
        lines, other = server.finish(completed=1)
    check("lines", lines, [])
    check("other stderr", other, [])


def admin(port, method, path, timeout=10):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=min(timeout, 10))
    try:
        connection.request(method, path)
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def check_admin_head(port, path, status, length):
    # Read to EOF so a client library cannot hide an unexpected HEAD body.
    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        sock.sendall(f"HEAD {path} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
        with sock.makefile("rb") as wire:
            check(f"HEAD {path} status", int(wire.readline().split()[1]), status)
            headers = http.client.parse_headers(wire)
            check(f"HEAD {path} length", headers.get("Content-Length"), str(length))
            check(f"HEAD {path} body", wire.read(), b"")


SAMPLE = re.compile(r'([a-z_]+)(?:\{(.*)\})? (\S+)')
LABEL = re.compile(r'([a-z_]+)="((?:[^"\\]|\\.)*)"')


def scrape(port, timeout=10):
    """The admin port's samples: {(name, ((label, value), ...)): value}."""
    status, body = admin(port, "GET", "/metrics", timeout)
    check("/metrics status", status, 200)
    samples = {}
    for line in body.decode().splitlines():
        if line.startswith("#"):
            continue
        match = SAMPLE.fullmatch(line)
        if match is None:
            raise RuntimeError(f"not a sample line: {line!r}")
        labels = tuple(LABEL.findall(match.group(2) or ""))
        samples[(match.group(1), labels)] = float(match.group(3))
    return samples


def requests_total(route, method, status, outcome="handled"):
    return ("roxum_http_requests_total", (("route", route), ("method", method), ("status", status), ("outcome", outcome)))


def wait_for(condition, label, timeout=15):
    deadline = time.monotonic() + timeout
    while (remaining := deadline - time.monotonic()) > 0:
        satisfied = condition(remaining)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if satisfied:
            return
        time.sleep(min(0.05, remaining))
    raise RuntimeError(f"timed out waiting for {label}")


def interrupted_writes(executable, directory):
    # Use the normal deadline for disconnects so a slow test runner can still close first.
    routes = ["/large-stream", "/large-buffered"]
    check_writes(executable, directory, [(route, "client_closed") for route in routes], disconnect=True)
    stalled = [(route, "timeout") for route in routes] + [("/crash-after-write", "crashed")]
    check_writes(executable, directory, stalled, disconnect=False)


def check_writes(executable, directory, cases, *, disconnect):
    port = free_port()
    timeout_ms = 30000 if disconnect else 500
    with running_server(executable, directory, "json_lines", metrics_port=port,
                        write_timeout_milliseconds=timeout_ms) as server:
        for count, (route, _) in enumerate(cases, 1):
            def recorded(remaining):
                return scrape(port, remaining).get(("roxum_queue_wait_seconds_count", ())) == count

            # Keep the receive window too small for the body. Only the disconnect
            # cases read the status and close before the server records the outcome.
            with socket.socket() as client:
                client.settimeout(5)
                client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8192)
                client.connect(("127.0.0.1", server.port))
                client.sendall(f"GET {route} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n".encode())
                if not disconnect:
                    wait_for(recorded, f"{route} write deadline", timeout=5)
                with client.makefile("rb") as response:
                    check("status before interruption", response.readline().split()[:2], [b"HTTP/1.1", b"200"])
            if disconnect:
                wait_for(recorded, f"{route} disconnect", timeout=5)
        samples = scrape(port)
        lines, other = server.finish()
    check("interrupted write logs", [(e["route"], e["status"], e["outcome"]) for e in lines],
          [(route, 200, outcome) for route, outcome in cases])
    for line in lines:
        route, outcome = line["route"], line["outcome"]
        check("interrupted write count", samples.get(requests_total(route, "GET", "200", outcome)), 1)
        if route == "/large-buffered":
            expected_bytes = 4 * 1024 * 1024
            check("interrupted buffered length", line["body_bytes"], expected_bytes)
            check("interrupted buffered counter",
                  samples.get(("roxum_http_response_body_bytes_total", (("route", route),))), expected_bytes)
        if not disconnect and line["duration_us"] < timeout_ms * 1000:
            raise RuntimeError(f"{route} ended before its write deadline: {line}")
    if not disconnect:
        check("crash after write failure", any("writer crashed after failed write" in msg for msg in other), True)


def interrupted_streams(executable, directory):
    port = free_port()
    crash_route = "/stream-crash/{id}"
    route = "/stream/{id}"
    body = b"abcabc"
    with (running_server(executable, directory, "json_lines", metrics_port=port) as server,
          closing(http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)) as client):
        # Once the first chunk has gone out, a crash cannot replace the response with a 500.
        client.request("GET", "/stream-crash/1")
        with client.getresponse() as response:
            check("status before writer crash", response.status, 200)
            try:
                response.read()
            except http.client.IncompleteRead as exc:
                check("chunk before writer crash", exc.partial, b"abc")
            else:
                raise RuntimeError("a crashed writer sent a complete response")
        client.close()

        client.request("GET", "/stream/1")
        with client.getresponse() as response:
            check("stream before disconnect", (response.status, response.read(len(body))), (200, body))
        client.close()
        # Both interrupted requests must be recorded before starting the drain.
        wait_for(lambda t: scrape(port, t).get(("roxum_queue_wait_seconds_count", ())) == 2, "the crash and disconnect", timeout=5)
        samples = scrape(port)

        with (closing(DrainConnection("127.0.0.1", server.port, timeout=5)) as drain,
              drain.stream("/stream/2", {"Accept-Encoding": "gzip"}) as response):
            check("stream before drain", (response.status, response.getheader("Content-Encoding")), (200, "gzip"))
            decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
            text = b""
            encoded_bytes = 0
            while len(text) < len(body):
                part = response.read1(65536)
                if not part:
                    raise RuntimeError("gzip response ended before both chunks arrived")
                encoded_bytes += len(part)
                text += decoder.decompress(part)
            check("gzip before drain", (text, decoder.eof), (body, False))
            server.process.terminate()
            tail = response.read()
            encoded_bytes += len(tail)
            check("gzip end", (decoder.decompress(tail), decoder.eof, decoder.unused_data), (b"", True, b""))
        lines, other = server.finish(signaled=True)

    observed = [(line.get("route"), line["status"], line["outcome"], line["body_bytes"]) for line in lines]
    check("stream logs", observed, [
        (crash_route, 200, "crashed", 3),
        (route, 200, "client_closed", len(body)),
        (route, 200, "drained", encoded_bytes),
    ])
    check("writer crash diagnostic", other, [
        f"Roc crashed: pid={lines[0]['pid']} GET /stream-crash/1 request_id={lines[0]['request_id']}: stream writer crash",
    ])
    check("writer crash count", samples.get(requests_total(crash_route, "GET", "200", "crashed")), 1)
    check("writer crash bytes", samples.get(("roxum_http_response_body_bytes_total", (("route", crash_route),))), 3)
    check("disconnect count", samples.get(requests_total(route, "GET", "200", "client_closed")), 1)
    check("disconnect bytes", samples.get(("roxum_http_response_body_bytes_total", (("route", route),))), len(body))


def route_labels(executable, directory):
    # Status alone cannot tell which branch of dispatch answered.
    cases = [("GET", "/denied", 405, "/denied"),
             ("POST", "/denied", 404, None),
             ("GET", "/nowhere", 404, "fallback")]
    port = free_port()
    with running_server(executable, directory, "json_lines_with_path", metrics_port=port) as server:
        check("metrics listeners", listening_ports(server.process.pid), sorted([server.port, port]))
        for method, path, status, _ in cases:
            check(path, server.request(method, path)[0], status)
        wait_for(lambda t: scrape(port, t).get(("roxum_queue_wait_seconds_count", ())) == len(cases),
                 "route labels")
        samples = scrape(port)
        lines, other = server.finish()
    check("diagnostics", other, [])
    for line, (_, _, _, route) in zip(lines, cases):
        check("route field present", "route" in line, route is not None)
    check("route labels", [(e["method"], e["path"], e["status"], e.get("route")) for e in lines], cases)
    for method, path, status, route in cases:
        check(path, samples.get(requests_total(route or "", method, str(status))), 1)


def metrics(executable, directory):
    with delay_server() as delay_port:
        port = free_port()
        with running_server(executable, directory, "off", metrics_port=port, delay_port=delay_port) as server:
            check_metrics(server, port, delay_port)


def check_metrics(server, port, delay_port):
    check("/live", admin(port, "GET", "/live"), (200, b"live\n"))
    check_admin_head(port, "/live", 200, len(b"live\n"))
    check_admin_head(port, "/ready", 200, len(b"ready\n"))
    check_admin_head(port, "/nowhere", 404, len(b"not found\n"))
    metrics_status, metrics_body = admin(port, "GET", "/metrics")
    check("metrics representation", bool(metrics_body), True)
    check_admin_head(port, "/metrics", metrics_status, len(metrics_body))
    check("/ready", admin(port, "GET", "/ready"), (200, b"ready\n"))
    check("POST /live", admin(port, "POST", "/live")[0], 405)
    check("unknown admin path", admin(port, "GET", "/nowhere")[0], 404)

    for _ in range(2):
        check("route", server.request("GET", "/users/42"), (200, b"user\n"))
    check("literal braces", server.request("GET", "/users/%7bid%7d"), (200, b"literal\n"))
    check("HEAD", server.request("HEAD", "/users/42"), (200, b""))
    check("nested route", server.request("GET", "/api/acme/items/7"), (200, b"item\n"))
    check("error reply", server.request("GET", "/teapot"), (418, b"teapot\n"))
    check("fallback", server.request("GET", "/nowhere"), (404, b"fallback\n"))
    check("405", server.request("POST", "/users/42")[0], 405)
    check("outbound call", server.request("GET", "/wait/50"), (200, b"waited\n"))

    samples = scrape(port)
    expected = {
        requests_total("/users/{id}", "GET", "200"): 2,
        requests_total("/users/%7Bid%7D", "GET", "200"): 1,
        requests_total("/users/{id}", "HEAD", "200"): 1,
        requests_total("/api/{tenant}/items/{id}", "GET", "200"): 1,
        requests_total("/teapot", "GET", "418"): 1,
        requests_total("fallback", "GET", "404"): 1,
        requests_total("", "POST", "405"): 1,
        requests_total("/wait/{milliseconds}", "GET", "200"): 1,
        ("roxum_http_request_duration_seconds_count", (("route", "/users/{id}"),)): 3,
        ("roxum_http_request_duration_seconds_bucket", (("route", "/users/{id}"), ("le", "+Inf"))): 3,
        ("roxum_http_response_body_bytes_total", (("route", "/users/{id}"),)): 10,
        ("roxum_http_response_body_bytes_total", (("route", "/users/%7Bid%7D"),)): 8,
        ("roxum_queue_wait_seconds_count", ()): 9,
        ("roxum_tcp_pool_wait_seconds_count", (("origin", f"127.0.0.1:{delay_port}"),)): 1,
        ("roxum_tcp_pool_hold_seconds_count", (("origin", f"127.0.0.1:{delay_port}"),)): 1,
        ("roxum_queued_requests", (("worker", "0"),)): 0,
        ("roxum_streams", (("worker", "0"),)): 0,
        ("roxum_worker_restarts_total", ()): 0,
        ("roxum_access_log_dropped_total", ()): 0,
        ("roxum_metrics_dropped_total", ()): 0,
    }
    for key, value in expected.items():
        check(f"sample {key!r}", samples.get(key), value)
    request_series = sorted(key for key in samples if key[0] == "roxum_http_requests_total")
    check("request series", request_series, sorted(key for key in expected if key[0] == "roxum_http_requests_total"))
    hold = samples[("roxum_tcp_pool_hold_seconds_sum", (("origin", f"127.0.0.1:{delay_port}"),))]
    if hold < 0.05:
        raise RuntimeError(f"the lease of the delayed call took {hold} s")
    for name in ["roxum_connections", "roxum_requests_in_progress", "roxum_request_memory_bytes"]:
        if (name, (("worker", "0"),)) not in samples:
            raise RuntimeError(f"no {name} for worker 0")

    # A worker killed with SIGKILL: the supervisor restarts it, counts the
    # restart, and keeps what the worker counted.
    [worker] = children(server.process.pid)
    os.kill(worker, 9)
    wait_for(lambda t: scrape(port, t).get(("roxum_worker_restarts_total", ())) == 1, "the restart to be counted")
    wait_for(lambda t: admin(port, "GET", "/ready", t)[0] == 200, "the restarted worker")
    check("route after the restart", server.request("GET", "/users/42"), (200, b"user\n"))
    # The client can receive the body before the worker records completion.
    counter = requests_total("/users/{id}", "GET", "200")
    wait_for(lambda t: scrape(port, t).get(counter) == 3, "the count across the restart to reach 3", timeout=5)

    # While a request holds the drain open, `/ready` answers 503.
    busy_result = []
    busy = threading.Thread(target=lambda: busy_result.append(server.request("GET", "/busy/1000")))
    busy.start()
    time.sleep(0.2)
    os.kill(server.process.pid, 15)
    wait_for(lambda t: admin(port, "GET", "/ready", t)[0] == 503, "/ready to answer 503 in the drain", timeout=5)
    busy.join(timeout=30)
    check("busy", busy_result, [(200, b"busy\n")])
    lines, other = server.finish(signaled=True)
    check("lines", lines, [])
    check("other stderr", other, [])


def main(executable):
    with tempfile.TemporaryDirectory(prefix="roxum-observability-") as directory:
        for case in [with_path, without_path, off, route_labels, interrupted_streams, interrupted_writes, metrics]:
            case(executable, directory)
            print(f"  {case.__name__}: ok")


if __name__ == "__main__":
    main(sys.argv[1])
