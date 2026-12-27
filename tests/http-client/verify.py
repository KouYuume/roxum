#!/usr/bin/env python3
"""HttpClient: a Roc handler calls upstream HTTP and HTTPS servers.

One worker serves every request. The upstream reads the last path segment
as an instruction (see `Upstream.respond`). The test checks framing
(Content-Length, chunked, until the end, 204, HEAD), the body limit at its
boundary, keep-alive reuse, deadlines, the per-origin limit, redirects
(count, method, cross-origin headers, https to http), the retry after a
stale idle connection, TLS (ECDSA and RSA, unknown CA, wrong name), and that
every request frees its memory.
"""
import gzip
import os
import pathlib
import select
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "tests" / "support"))
from roxum_process import check_contract_markers, read_port, stop  # noqa: E402

SECRET = "http-client-secret-7c2e"
INVALID_SECRET = "invalid-token-9ef4\nsecond-line"


class Upstream:
    def __init__(self, context=None):
        upstream = self
        self.lock = threading.Lock()
        self.accepts = 0
        self.early_closes = 0
        self.active = 0
        self.max_active = 0
        self.release_holders = threading.Event()
        self.seen = []

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self):
                super().setup()
                self.flaky_served = {}
                with upstream.lock:
                    upstream.accepts += 1

            def log_message(self, *args):
                pass

            def parse_request(self):
                # Close on the request line, while later writes may still be pending.
                if (self.raw_requestline.startswith(b"GET /flaky-early ")
                        and self.flaky_served.get("flaky-early")):
                    with upstream.lock:
                        upstream.early_closes += 1
                    self.close_connection = True
                    self.connection.shutdown(socket.SHUT_RDWR)
                    return False
                return super().parse_request()

            def do_GET(self):
                upstream.respond(self)

            do_POST = do_GET
            do_HEAD = do_GET

        class Server(ThreadingHTTPServer):
            daemon_threads = True
            # The per-origin limit check opens 64 connections at once; with
            # socketserver's backlog of 5, Linux drops some of the SYNs and
            # they arrive a second later.
            request_queue_size = 128

            def handle_error(self, request, client_address):
                # Resets from connections the test closes on purpose.
                pass

            def get_request(self):
                connection, address = super().get_request()
                if context is not None:
                    connection = context.wrap_socket(connection, server_side=True, do_handshake_on_connect=False)
                return connection, address

            def finish_request(self, request, client_address):
                if context is not None:
                    try:
                        request.do_handshake()
                    except (ssl.SSLError, OSError):
                        return
                super().finish_request(request, client_address)

        self.server = Server(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def counts(self):
        with self.lock:
            return self.accepts

    def respond(self, handler):
        segment = handler.path.rsplit("/", 1)[-1]
        length = int(handler.headers.get("Content-Length") or 0)
        body = handler.rfile.read(length) if length else b""
        with self.lock:
            self.seen.append((handler.command, segment, dict(handler.headers), body))

        def send(status, payload, headers=()):
            handler.send_response(status)
            for name, value in headers:
                handler.send_header(name, value)
            if status not in (204, 304):
                handler.send_header("Content-Length", str(len(payload)))
            handler.end_headers()
            if handler.command != "HEAD":
                handler.wfile.write(payload)

        if segment == "hello":
            send(200, b"hello")
        elif segment == "host":
            send(200, handler.headers["Host"].encode())
        elif segment == "redirect-upper":
            send(302, b"", [("Location", f"http://LOCALHOST:{self.port}/host")])
        elif segment == "connection-option":
            # Leave the socket open so only the client's reuse decision is tested.
            handler.close_connection = False
            options = handler.headers.get_all("Connection", [])
            result = {("close",): b"close", ("keep-alive",): b"keep-alive", (SECRET,): b"other"}
            send(200, result.get(tuple(options), b"unexpected"))
        elif segment == "method":
            send(200, f"{handler.command} {body.decode()} {handler.headers.get('Content-Type')}".encode())
        elif segment in ("chunked", "complete-chunks"):
            handler.send_response(200)
            if segment == "complete-chunks":
                handler.send_header("Connection", "close")
            handler.send_header("Transfer-Encoding", "chunked")
            handler.end_headers()
            handler.wfile.write(b"5;ext=1\r\nhello\r\n6\r\n chunk\r\n0\r\nX-Trailer: t\r\n\r\n")
        elif segment in ("until-close", "until-notify"):
            handler.send_response(200)
            handler.send_header("Connection", "close")
            handler.end_headers()
            handler.wfile.write(b"until the end")
            handler.close_connection = True
            if segment == "until-notify":
                # Send close_notify without waiting for a reciprocal alert.
                handler.connection.setblocking(False)
                try:
                    handler.connection.unwrap()
                except ssl.SSLWantReadError:
                    pass
        elif segment == "complete-length":
            send(200, b"complete", [("Connection", "close")])
        elif segment == "dribble":
            # Every byte of the response in its own write.
            raw = b"HTTP/1.1 200 OK\r\nContent-Length: 7\r\n\r\ndribble"
            for index in range(len(raw)):
                handler.wfile.write(raw[index:index + 1])
                handler.wfile.flush()
                time.sleep(0.001)
        elif segment == "no-content":
            send(204, b"")
        elif segment.startswith("big-"):
            send(200, b"x" * int(segment[4:]))
        elif segment == "hold":
            with self.lock:
                self.active += 1
                self.max_active = max(self.max_active, self.active)
            self.release_holders.wait()
            with self.lock:
                self.active -= 1
            send(200, segment.encode())
        elif segment == "hang":
            time.sleep(2)
            handler.close_connection = True
        elif segment.startswith("hex-port-"):
            port = int(segment.removeprefix("hex-port-"))
            send(302, b"", [("Location", f"//127.0.0.1:{port:#x}/hello")])
        elif segment.startswith("bracketed-host-"):
            port = int(segment.removeprefix("bracketed-host-"))
            send(302, b"", [("Location", f"http://[localhost]:{port}/hello")])
        elif segment == "relative-query":
            send(302, b"", [("Location", "next?at=12:30#part:1")])
        elif segment == "relative-query-nbsp":
            location = "next?q=x\u00a0 \t"
            send(302, b"", [("Location", location.encode().decode("latin1"))])
        elif handler.raw_requestline.startswith(b"GET /next?"):
            # BaseHTTPRequestHandler splits on Unicode whitespace, including the final 0xA0.
            send(200, handler.raw_requestline.removeprefix(b"GET ").rsplit(b" ", 1)[0])
        elif segment.startswith("redirect-"):
            # `redirect-N` redirects N times in all.
            remaining = int(segment[len("redirect-"):])
            target = f"redirect-{remaining - 1}" if remaining > 1 else "hello"
            send(302, b"", [("Location", target)])
        elif segment == "see-other":
            send(303, b"", [("Location", "/x/method")])
        elif segment == "temporary":
            send(307, b"", [("Location", "/x/method")])
        elif segment.startswith("rewrite-"):
            send(int(segment.removeprefix("rewrite-")), b"", [("Location", "/x/body-fields")])
        elif segment == "body-fields":
            fields = ("Content-Type", "Content-Encoding", "Content-Language", "X-Kept")
            present = " ".join(name for name in fields if name in handler.headers)
            send(200, f"{handler.command} body={body.decode()} {present}".encode())
        elif segment.startswith("to-other-"):
            port = segment[len("to-other-"):]
            send(302, b"", [("Location", f"http://localhost:{port}/x/headers")])
        elif segment == "to-same":
            send(302, b"", [("Location", "/x/headers")])
        elif segment.startswith("to-plain-"):
            port = segment[len("to-plain-"):]
            send(302, b"", [("Location", f"http://127.0.0.1:{port}/x/hello")])
        elif segment == "headers":
            send(200, f"auth={handler.headers.get('Authorization')} kept={handler.headers.get('X-Kept')}".encode())
        elif segment.startswith("flaky"):
            # Answers once per connection and segment; a second request on
            # the same connection gets it closed with no answer, as when a
            # server closes an idle connection just as the client reuses it.
            handler.flaky_served[segment] = handler.flaky_served.get(segment, 0) + 1
            if handler.flaky_served[segment] > 1:
                handler.close_connection = True
                handler.connection.shutdown(socket.SHUT_RDWR)
                return
            send(200, b"flaky")
        elif segment == "accept":
            values = handler.headers.get_all("Accept-Encoding", [])
            # Report only known combinations, never the secret bytes.
            accepted = {(): "None", ("identity",): "identity", ("gzip",): "gzip", ("gzip, zstd",): "gzip, zstd", (SECRET,): "secret"}
            send(200, f"accept={accepted.get(tuple(values), 'unexpected')}".encode())
        elif segment == "accept-same":
            send(302, b"", [("Location", "/x/accept")])
        elif segment == "accept-other":
            send(302, b"", [("Location", f"http://localhost:{self.port}/x/accept")])
        elif segment == "range":
            span = handler.headers.get("Range")
            accepted = handler.headers.get_all("Accept-Encoding")
            if accepted == ["identity"] and span == "bytes=0-1":
                send(206, b"pa", [("Content-Range", "bytes 0-1/6")])
            elif accepted == ["gzip"] and span in ("bytes=0-1", "bytes=0-"):
                data = RANGE_GZIP[:2] if span == "bytes=0-1" else RANGE_GZIP
                send(206, data, [("Content-Encoding", "gzip"),
                                 ("Content-Range", f"bytes 0-{len(data)-1}/{len(RANGE_GZIP)}")])
            else:
                send(400, b"unexpected range request")
        elif segment in ("nbsp", "nbsp-list"):
            # BaseHTTPRequestHandler encodes header strings as Latin-1.
            value = "\u00a0gzip\u00a0" if segment == "nbsp" else "gzip,\u00a0"
            send(200, b"abc", [("Content-Encoding", value.encode().decode("latin1"))])
        elif segment == "ows":
            send(200, gzip.compress(b"abc"), [("Content-Encoding", " \tgzip\t ")])
        elif segment == "gzip-body":
            send(200, gzip.compress(b"compressed hello"), [("Content-Encoding", "gzip")])
        elif segment in MISSING_FRAMES:
            send(200, b"", [("Content-Encoding", MISSING_FRAMES[segment])])
        elif segment in ("gzip-no-chunks", "gzip-until-close"):
            handler.send_response(200)
            handler.send_header("Content-Encoding", "gzip")
            if segment == "gzip-no-chunks":
                handler.send_header("Transfer-Encoding", "chunked")
                handler.end_headers()
                handler.wfile.write(b"0\r\n\r\n")
            else:
                handler.send_header("Connection", "close")
                handler.end_headers()
                handler.close_connection = True
        elif segment == "one-byte-gzip":
            send(200, b"x", [("Content-Encoding", "gzip")])
        elif segment == "empty-gzip":
            send(200, gzip.compress(b""), [("Content-Encoding", "gzip")])
        elif segment == "empty-zstd":
            send(200, ZSTD_EMPTY, [("Content-Encoding", "zstd")])
        elif segment in ("encoded-204", "encoded-205", "encoded-304"):
            send(int(segment.removeprefix("encoded-")), b"", [("Content-Encoding", "gzip")])
        elif segment in ("stack-list", "stack-lines"):
            fields = [("Content-Encoding", "zstd,\tX-GZip")] if segment == "stack-list" else [
                ("Content-Encoding", "Zstd"), ("content-encoding", "gzip")]
            send(200, STACKED_HELLO, fields)
        elif segment == "stack-unknown":
            send(200, b"opaque", [("Content-Encoding", "gzip"), ("Content-Encoding", "br")])
        elif segment == "stack-unknown-inner":
            send(200, b"opaque", [("Content-Encoding", "br, gzip")])
        elif segment == "stack-intermediate":
            # The inner gzip stream exceeds the limit even though it expands to zero bytes.
            send(200, gzip.compress(gzip.compress(b"") * 51), [("Content-Encoding", "gzip, gzip")])
        elif segment == "stack-bad-inner":
            send(200, gzip.compress(b"not zstd"), [("Content-Encoding", "zstd, gzip")])
        elif segment in ("stack-missing-frame", "stack-empty-body"):
            inner = b"" if segment == "stack-missing-frame" else ZSTD_EMPTY
            send(200, gzip.compress(inner), [("Content-Encoding", "zstd, gzip")])
        elif segment.startswith("stack-size-"):
            payload = b"x" * int(segment.removeprefix("stack-size-"))
            send(200, gzip.compress(gzip.compress(payload)), [("Content-Encoding", "gzip, gzip")])
        elif segment == "gzip-members":
            members = gzip.compress(b"first") + gzip.compress(b"") + gzip.compress(b" last")
            send(200, members, [("Content-Encoding", "gzip")])
        elif segment == "gzip-truncated":
            send(200, gzip.compress(b"first") + gzip.compress(b"last")[:-1], [("Content-Encoding", "gzip")])
        elif segment.startswith("gzip-pair-"):
            total = int(segment.removeprefix("gzip-pair-"))
            members = gzip.compress(b"a" * 500) + gzip.compress(b"b" * (total - 500))
            send(200, members, [("Content-Encoding", "gzip")])
        elif segment == "zstd-body":
            send(200, ZSTD_HELLO, [("Content-Encoding", "zstd")])
        elif segment == "br-body":
            send(200, b"brotli-bytes", [("Content-Encoding", "br")])
        elif segment == "bad-gzip":
            send(200, b"not gzip at all", [("Content-Encoding", "gzip")])
        elif segment.startswith("gzip-big-"):
            send(200, gzip.compress(b"x" * int(segment[len("gzip-big-"):])), [("Content-Encoding", "gzip")])
        elif segment.startswith("status-"):
            code = segment.removeprefix("status-").encode("ascii")
            handler.wfile.write(b"HTTP/1.1 " + code + b" Test\r\nContent-Length: 1\r\n\r\nx")
        elif segment == "garbage":
            handler.wfile.write(b"NOT HTTP\r\n\r\n")
            handler.close_connection = True
        else:
            send(404, b"no such instruction")


# "zstd hello" compressed by `zstd` (Python has no Zstandard here).
ZSTD_HELLO = bytes.fromhex("28b52ffd04585100007a7374642068656c6c6f05dcba63")
ZSTD_EMPTY = bytes.fromhex("28b52ffd2000010000")
RANGE_GZIP = gzip.compress(b"packed", mtime=0)
STACKED_HELLO = gzip.compress(ZSTD_HELLO, mtime=0)
MISSING_FRAMES = {
    "missing-gzip": "gzip",
    "missing-zstd": "zstd",
    "missing-stack": "zstd, gzip",
    "missing-unknown": "br, gzip",
}


def get(port, path):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=30) as response:
        return response.read().decode().rstrip("\n")


def timed_requests(port, paths):
    def send(path):
        started = time.monotonic()
        result = get(port, path)
        return path, result, time.monotonic() - started

    with ThreadPoolExecutor(max_workers=len(paths)) as workers:
        return list(workers.map(send, paths))


def check(label, actual, expected):
    if actual != expected:
        raise RuntimeError(f"{label}: expected {expected!r}, got {actual!r}")


def tls_context(certificates, name):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificates / f"{name}.pem", certificates / f"{name}.key")
    return context


def main(executable, certificates, contract_alloc):
    plain = Upstream()
    ec = Upstream(tls_context(certificates, "server-ec"))
    rsa = Upstream(tls_context(certificates, "server-rsa"))
    closed = socket.create_server(("127.0.0.1", 0))
    closed_port = closed.getsockname()[1]
    closed.close()

    with tempfile.TemporaryDirectory() as directory:
        config = pathlib.Path(directory) / "config"
        config.mkdir()
        (config / "local.toml").write_text(
            f"plain_port = {plain.port}\nec_port = {ec.port}\nrsa_port = {rsa.port}\nclosed_port = {closed_port}\n"
            f"ca_file = \"{certificates / 'ca.pem'}\"\n")
        environment = {**os.environ, "ROXUM_TEST_SECRET": SECRET, "ROXUM_TEST_INVALID_SECRET": INVALID_SECRET,
                       "ROXUM_TEST_CLOSE": "close"}
        requests = 0
        with tempfile.TemporaryFile() as stderr:
            server = subprocess.Popen([executable], cwd=directory, env=environment, stdout=subprocess.PIPE,
                                      stderr=stderr, text=True, start_new_session=True)
            try:
                port = read_port(server)

                # The first handler runs after startup, before any origin pool exists.
                check("configure before the first outbound request", get(port, "/configure-late/plain/hello"),
                      "HttpClientInvalidConfig")
                check("no connection after rejected configuration", plain.counts(), 0)
                requests += 1

                # Even a later secret header must be checked before opening a connection.
                for target in ("refused", "plain"):
                    check("invalid second secret", get(port, f"/bad-secret/{target}/hello"),
                          "HttpClientInvalidHeader X-Token")
                    requests += 1
                check("no connection for an invalid secret", plain.counts(), 0)
                check("signed port", get(port, "/get/signed-port/hello"), "HttpClientInvalidUrl")
                check("no connection for a signed port", plain.counts(), 0)
                requests += 1
                check("bracketed IPv4", get(port, "/get/bracketed-ipv4/hello"), "HttpClientInvalidUrl")
                check("no connection for bracketed IPv4", plain.counts(), 0)
                requests += 1

                # The first valid request closes its connection, leaving no origin pool.
                check("first request with Connection: close", get(port, "/close/plain/hello"), "200 hello")
                check("configure after the last connection closes", get(port, "/configure-late/plain/hello"),
                      "HttpClientInvalidConfig")
                requests += 2

                # A separate listener cannot reuse the redirecting connection.
                # Leave any attempted connection queued until the request returns.
                for case in ("hex-port", "bracketed-host"):
                    with socket.create_server(("127.0.0.1", 0)) as target:
                        path = f"/get/plain/{case}-{target.getsockname()[1]}"
                        check(path, get(port, path), "HttpClientInvalidUrl")
                        check(f"no connection for {case}", select.select([target], [], [], 0)[0], [])
                        requests += 1

                cases = [
                    # Framing.
                    ("/get/plain/hello", "200 hello"),
                    ("/get/plain/chunked", "200 hello chunk"),
                    ("/get/plain/until-close", "200 until the end"),
                    # TLS needs close_notify only when closure delimits the body.
                    ("/get/ec/until-notify", "200 until the end"),
                    ("/get/ec/complete-length", "200 complete"),
                    ("/get/ec/complete-chunks", "200 hello chunk"),
                    ("/get/ec/until-close", "HttpClientClosed"),
                    ("/get/plain/dribble", "200 dribble"),
                    ("/get/plain/no-content", "204 "),
                    ("/inspect/plain/big-0", "200  [Content-Length=0]"),
                    ("/head/plain/hello", "200 "),
                    ("/get/plain/missing", "404 no such instruction"),
                    ("/get/plain/garbage", "HttpClientInvalidResponse"),
                    # The highest valid status is still a response.
                    ("/get/plain/status-599", "599 x"),
                    # The body limit of 1,000 bytes: just under, at, and over.
                    ("/small/plain/big-999", "200 " + "x" * 999),
                    ("/small/plain/big-1000", "200 " + "x" * 1000),
                    ("/small/plain/big-1001", "HttpClientBodyTooLarge"),
                    # Decompression: Accept-Encoding is sent unless the
                    # app sets it; gzip and Zstandard come back decompressed,
                    # whoever asked, within the limit; other codings and a
                    # client that does not decompress get the bytes.
                    ("/get/plain/accept", "200 accept=gzip, zstd"),
                    # A secret Authorization header leaves the default offer intact.
                    ("/secret/plain/accept", "200 accept=gzip, zstd"),
                    ("/own-accept/plain/accept", "200 accept=gzip"),
                    # A secret override survives a same-origin redirect. Once
                    # it is stripped, the new origin gets the default offer.
                    ("/secret-accept/plain/accept", "200 accept=secret"),
                    ("/secret-accept/plain/accept-same", "200 accept=secret"),
                    ("/secret-accept/plain/accept-other", "200 accept=gzip, zstd"),
                    ("/own-accept/plain/accept-other", "200 accept=gzip"),
                    ("/raw/plain/accept", "200 accept=None"),
                    ("/raw-secret-accept/plain/accept", "200 accept=secret"),
                    ("/raw-secret-accept/plain/accept-other", "200 accept=None"),
                    # Recompute the default when a redirect drops a secret Range header.
                    ("/range/plain/range", "206 pa"),
                    ("/secret-range/plain/accept-same", "200 accept=identity"),
                    ("/secret-range/plain/accept-other", "200 accept=gzip, zstd"),
                    # A server can ignore Range and return a complete encoded response.
                    ("/range/plain/gzip-body", "200 compressed hello"),
                    ("/get/plain/gzip-body", "200 compressed hello"),
                    # A missing outer frame and a truncated frame both fail. A complete frame can decode to zero bytes.
                    ("/get/plain/missing-gzip", "HttpClientInvalidResponse"),
                    ("/get/plain/missing-zstd", "HttpClientInvalidResponse"),
                    ("/get/plain/missing-stack", "HttpClientInvalidResponse"),
                    ("/get/plain/gzip-no-chunks", "HttpClientInvalidResponse"),
                    ("/get/plain/gzip-until-close", "HttpClientInvalidResponse"),
                    ("/get/plain/one-byte-gzip", "HttpClientInvalidResponse"),
                    ("/inspect/plain/empty-gzip", "200  []"),
                    ("/inspect/plain/empty-zstd", "200  []"),
                    # No decoding for bodyless responses, unsupported coding lists or raw clients.
                    ("/head/plain/gzip-body", "200  (gzip)"),
                    ("/inspect/plain/encoded-204", "204  [Content-Encoding=gzip]"),
                    ("/inspect/plain/encoded-205", "205  [Content-Encoding=gzip|Content-Length=0]"),
                    ("/inspect/plain/encoded-304", "304  [Content-Encoding=gzip]"),
                    ("/inspect/plain/missing-unknown", "200  [Content-Encoding=br, gzip|Content-Length=0]"),
                    ("/inspect-raw/plain/missing-gzip", "200  [Content-Encoding=gzip|Content-Length=0]"),
                    ("/inspect/plain/ows", "200 abc []"),
                    ("/inspect/plain/nbsp", "200 abc [Content-Encoding=\u00a0gzip\u00a0|Content-Length=3]"),
                    ("/inspect/plain/nbsp-list", "200 abc [Content-Encoding=gzip,\u00a0|Content-Length=3]"),
                    # One ordered list, whether sent as one field line or several.
                    ("/inspect/plain/stack-lines", "200 zstd hello []"),
                    ("/inspect/plain/stack-list", "200 zstd hello []"),
                    ("/inspect/plain/stack-unknown", "200 opaque [Content-Encoding=gzip|Content-Encoding=br|Content-Length=6]"),
                    ("/inspect/plain/stack-unknown-inner", "200 opaque [Content-Encoding=br, gzip|Content-Length=6]"),
                    ("/get/plain/stack-bad-inner", "HttpClientInvalidResponse"),
                    ("/get/plain/stack-missing-frame", "HttpClientInvalidResponse"),
                    ("/inspect/plain/stack-empty-body", "200  []"),
                    ("/small/plain/stack-intermediate", "HttpClientBodyTooLarge"),
                    ("/small/plain/stack-size-999", "200 " + "x" * 999),
                    ("/small/plain/stack-size-1000", "200 " + "x" * 1000),
                    ("/small/plain/stack-size-1001", "HttpClientBodyTooLarge"),
                    ("/get/plain/gzip-members", "200 first last"),
                    ("/get/plain/gzip-truncated", "HttpClientInvalidResponse"),
                    # The 1000-byte limit applies to the sum of all members.
                    ("/small/plain/gzip-pair-999", "200 " + "a" * 500 + "b" * 499),
                    ("/small/plain/gzip-pair-1000", "200 " + "a" * 500 + "b" * 500),
                    ("/small/plain/gzip-pair-1001", "HttpClientBodyTooLarge"),
                    ("/own-accept/plain/gzip-body", "200 compressed hello"),
                    ("/get/plain/zstd-body", "200 zstd hello"),
                    ("/get/plain/br-body", "200 brotli-bytes (br)"),
                    ("/get/plain/bad-gzip", "HttpClientInvalidResponse"),
                    ("/small/plain/gzip-big-1000", "200 " + "x" * 1000),
                    ("/small/plain/gzip-big-1001", "HttpClientBodyTooLarge"),
                    ("/small/plain/gzip-big-100000000", "HttpClientBodyTooLarge"),
                    # Methods and bodies.
                    ("/post/plain/method", "200 POST payload text/plain"),
                    # Redirects: 10 are followed, 11 are too many; the small
                    # client follows 2.
                    ("/get/plain/redirect-10", "200 hello"),
                    ("/get/plain/redirect-11", "HttpClientTooManyRedirects"),
                    ("/small/plain/redirect-2", "200 hello"),
                    ("/small/plain/redirect-3", "HttpClientTooManyRedirects"),
                    # Preserve the query and omit the fragment on the wire.
                    ("/get/plain/relative-query", "200 /next?at=12:30"),
                    # Strip field padding but keep the trailing UTF-8 non-breaking space.
                    ("/get/plain/relative-query-nbsp", "200 /next?q=x\u00a0"),
                    # 303 turns a POST into a GET without a body or its
                    # Content-Type; 307 repeats it.
                    ("/post/plain/see-other", "200 GET  None"),
                    ("/post/plain/temporary", "200 POST payload text/plain"),
                    # Same-origin redirects keep unrelated secrets. Body fields
                    # follow the body even when supplied as secret headers.
                    ("/post-secret/plain/rewrite-301", "200 GET body= X-Kept"),
                    ("/post-secret/plain/rewrite-302", "200 GET body= X-Kept"),
                    ("/post-secret/plain/rewrite-303", "200 GET body= X-Kept"),
                    ("/post-secret/plain/rewrite-307", "200 POST body=payload Content-Type Content-Encoding Content-Language X-Kept"),
                    ("/post-secret/plain/rewrite-308", "200 POST body=payload Content-Type Content-Encoding Content-Language X-Kept"),
                    # Credentials stay on the same origin and are dropped on
                    # another; other headers stay.
                    ("/auth/plain/to-same", "200 auth=Basic dXNlcjpwYXNz kept=kept"),
                    (f"/auth/plain/to-other-{plain.port}", "200 auth=None kept=kept"),
                    ("/secret/plain/to-same", f"200 auth=Bearer {SECRET} kept=None"),
                    (f"/secret/plain/to-other-{plain.port}", "200 auth=None kept=None"),
                    (f"/get/ec/to-plain-{plain.port}", "HttpClientInsecureRedirect"),
                    # TLS.
                    ("/get/ec/hello", "200 hello"),
                    ("/system/ec/hello", "TcpTlsFailed"),
                    ("/get/wrong-name/hello", "TcpTlsFailed"),
                    # Errors before and while connecting.
                    ("/get/refused/hello", "TcpConnectFailed"),
                    ("/get/unresolvable/hello", "TcpResolveFailed"),
                    ("/get/ftp/hello", "HttpClientInvalidUrl"),
                    ("/bad-header/plain/hello", "HttpClientInvalidHeader X-Bad"),
                    ("/bad-method/plain/hello", "HttpClientInvalidMethod"),
                    # The limits are set in init!; once origins are in use
                    # they cannot change.
                    ("/configure-late/plain/hello", "HttpClientInvalidConfig"),
                ]
                for path, expected in cases:
                    check(path, get(port, path), expected)
                requests += len(cases)
                # The upstream leaves the socket open. Both an out-of-range code
                # and a wrong-width code must make the client discard it.
                for code in ("600", "0200"):
                    path = f"/get/plain/status-{code}"
                    check(path, get(port, path), "HttpClientInvalidResponse")
                    before = plain.counts()
                    check(f"recovery after {code}", get(port, "/get/plain/hello"), "200 hello")
                    check(f"fresh connection after {code}", plain.counts(), before + 1)
                    requests += 2

                # A client that does not decompress gets the gzip bytes and
                # their Content-Encoding.
                raw = get(port, "/raw/plain/gzip-body")
                if not raw.endswith(" (gzip)") or "compressed hello" in raw:
                    raise RuntimeError(f"a client that does not decompress got {raw!r}")
                # Neither a fragment nor a complete frame may change the offsets in a 206.
                for call, data in (("range-gzip", RANGE_GZIP[:2]), ("range-whole", RANGE_GZIP)):
                    expected = ",".join(map(str, data))
                    check(call, get(port, f"/{call}/plain/range"),
                          f"206 {expected} [Content-Encoding=gzip|Content-Range=bytes 0-{len(data)-1}/{len(RANGE_GZIP)}"
                          f"|Content-Length={len(data)}]")
                    requests += 1
                wire_bytes = ",".join(map(str, STACKED_HELLO))
                check("raw stacked response", get(port, "/inspect-raw/plain/stack-lines"),
                      f"200 {wire_bytes} [Content-Encoding=Zstd|content-encoding=gzip|Content-Length={len(STACKED_HELLO)}]")
                requests += 2
                bad = [seen for seen in plain.seen if seen[1] == "hello" and "Injected" in seen[2]]
                check("no injected header reached the server", bad, [])

                # Keep-alive: later requests reuse the connection.
                get(port, "/get/plain/hello")
                accepts = plain.counts()
                for _ in range(10):
                    check("reuse", get(port, "/get/plain/hello"), "200 hello")
                check("connections after reuse", plain.counts(), accepts)
                # An unrelated secret permits reuse. A secret Connection field
                # can contain close, so the next request needs a fresh socket.
                check("unrelated secret", get(port, "/secret/plain/hello"), "200 hello")
                check("reuse after unrelated secret", get(port, "/get/plain/hello"), "200 hello")
                check("unrelated secret connections", plain.counts(), accepts)
                requests += 2
                for call, option, fresh in (
                    ("keep-alive", "keep-alive", 0),
                    ("close", "close", 1),
                    ("secret-close", "close", 1),
                    ("secret-option", "other", 1),
                ):
                    check(call, get(port, f"/{call}/plain/connection-option"), f"200 {option}")
                    before = plain.counts()
                    check("next request", get(port, "/get/plain/hello"), "200 hello")
                    check(f"connections after {call}", plain.counts(), before + fresh)
                    requests += 2
                accepts = ec.counts()
                for _ in range(3):
                    check("tls reuse", get(port, "/get/ec/hello"), "200 hello")
                check("tls connections after reuse", ec.counts(), accepts)
                requests += 14

                # The pool ignores host case. Each request keeps its own Host field.
                for upstream, target, alternate, spelling in (
                    (plain, "other", "upper", "LOCALHOST"),
                    (ec, "ec", "ec-mixed", "LoCaLhOsT"),
                ):
                    check("lowercase host", get(port, f"/get/{target}/host"), f"200 localhost:{upstream.port}")
                    accepts = upstream.counts()
                    check("original Host field", get(port, f"/get/{alternate}/host"), f"200 {spelling}:{upstream.port}")
                    check(f"reuse across host case for {target}", upstream.counts(), accepts)
                    requests += 2
                accepts = plain.counts()
                check("case-only redirect", get(port, "/get/other/redirect-upper"), f"200 LOCALHOST:{plain.port}")
                check("reuse across case-only redirect", plain.counts(), accepts)
                # The same host on another TLS port or with another trust store stays separate.
                before = len(rsa.seen)
                check("RSA response", get(port, "/get/rsa/chunked"), "200 hello chunk")
                check("separate TLS port", len(rsa.seen), before + 1)
                check("separate TLS trust", get(port, "/system/ec-mixed/hello"), "TcpTlsFailed")
                requests += 3

                # An idle connection the server closes as it is reused: a GET
                # is sent again on a new connection, a POST is not, and a
                # client with retries off returns the error.
                check("flaky first", get(port, "/get/plain/flaky"), "200 flaky")
                check("flaky again", get(port, "/get/plain/flaky"), "200 flaky")
                check("flaky post first", get(port, "/post/plain/flaky-post"), "200 flaky")
                check("flaky post again", get(port, "/post/plain/flaky-post"), "HttpClientClosed")
                check("flaky no retry first", get(port, "/get-no-retry/plain/flaky-no-retry"), "200 flaky")
                check("flaky no retry again", get(port, "/get-no-retry/plain/flaky-no-retry"), "HttpClientClosed")
                # The extra header is a separate write before the final CRLF.
                for _ in range(4):
                    check("early close during GET", get(port, "/secret/plain/flaky-early"), "200 flaky")
                # Only the first call starts without a previous flaky-early response.
                with plain.lock:
                    check("request-line disconnects on reuse", plain.early_closes, 3)
                requests += 10
                posts = [seen for seen in plain.seen if seen[0] == "POST" and seen[1] == "flaky-post"]
                check("the second POST was not sent again", len(posts), 2)

                # The deadline: a server that never answers.
                started = time.monotonic()
                check("hang", get(port, "/timeout/plain/hang"), "HttpClientTimedOut")
                overshoot = time.monotonic() - started - 0.3
                if overshoot > 0.2:
                    raise RuntimeError(f"the 300 ms deadline was overshot by {overshoot * 1000:.0f} ms")
                requests += 1

                # Fill all 64 slots for localhost. Changing only the case of
                # the host must still wait for a slot until the 300 ms deadline.
                plain.max_active = 0
                holders = []
                holder_threads = []
                try:
                    for _ in range(64):
                        thread = threading.Thread(target=lambda: holders.append(get(port, "/get/other/hold")))
                        thread.start()
                        holder_threads.append(thread)
                    deadline = time.monotonic() + 3
                    while plain.active < 64 and time.monotonic() < deadline:
                        time.sleep(0.01)
                    if plain.active < 64:
                        raise RuntimeError(f"only {plain.active} of 64 holding requests reached the upstream at once")
                    waiting = timed_requests(port, ["/timeout/other/hold", "/timeout/upper/hold"] * 3)
                    # A different host on the same listener has its own slots.
                    check("separate IP origin", get(port, "/timeout/plain/hello"), "200 hello")
                finally:
                    plain.release_holders.set()
                    for thread in holder_threads:
                        thread.join()
                requests += len(holder_threads) + len(waiting) + 1
                check("holders", holders, ["200 hold"] * 64)
                for path, result, elapsed in waiting:
                    check(path, result, "HttpClientBusy")
                    # Allow 30 ms of margin on the 300 ms deadline, but reject an immediate refusal.
                    if elapsed < 0.27:
                        raise RuntimeError(f"{path} returned busy after only {elapsed * 1000:.1f} ms")
                if plain.max_active > 64:
                    raise RuntimeError(f"{plain.max_active} connections to one origin at once")
            finally:
                status = stop(server)
            if status != 0:
                raise RuntimeError(f"server shutdown returned {status}")
            stderr.seek(0)
            log = stderr.read().decode(errors="replace")
        if SECRET in log or INVALID_SECRET.splitlines()[0] in log:
            raise RuntimeError("the secret appeared in the server's output")
        other = [line for line in log.splitlines() if line != "roxum-contract-request-ok"]
        if other:
            raise RuntimeError("unexpected stderr:\n" + "\n".join(other[:20]))
        check_contract_markers(log, requests, tracking=contract_alloc)
        print(f"deadline overshoot {overshoot * 1000:.1f} ms")


if __name__ == "__main__":
    main(sys.argv[1], pathlib.Path(sys.argv[2]), os.environ.get("ROXUM_CONTRACT_ALLOC") == "1")
