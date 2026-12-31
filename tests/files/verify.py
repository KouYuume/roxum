#!/usr/bin/env python3
"""M22a and M22b: files served from a root with Reply.file and Files.serve.

The test prepares public/ in the server's working directory, with links that
stay inside it and links that lead out of it. Checks: bytes, Content-Type,
Content-Length and HEAD, 404 for what is missing, a directory, or out of the
root, a large file without the worker's memory growing, other requests going
on beside a client that does not read, and no file left open by clients
that go half way.
"""
from contextlib import ExitStack
from email.utils import formatdate, parsedate_to_datetime
import gzip
import http.client
import json
import os
import pathlib
import platform
import socket
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "tests" / "support"))
from roxum_process import await_contract_markers, resident_kib, children, read_port, ready_workers, stop  # noqa: E402

APP_DATE = 1_699_999_999
DATE_OFFSETS = (("before", -1), ("at", 0), ("after", 1))
BIG_BYTES = 32 * 1024 * 1024


def check(label, actual, expected):
    if actual != expected:
        raise RuntimeError(f"{label}: expected {expected!r}, got {actual!r}")


def fetch(port, path, method="GET"):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request(method, path)
        response = connection.getresponse()
        body = response.read()
        return response.status, response.getheader("Content-Type"), response.getheader("Content-Length"), body
    finally:
        connection.close()


def open_files(pid):
    if platform.system() == "Linux":
        return len(os.listdir(f"/proc/{pid}/fd"))
    output = subprocess.run(["lsof", "-p", str(pid)], check=True, capture_output=True, text=True).stdout
    return len(output.splitlines())


# Empty/small bodies and the nearest lengths around the 64 KiB transfer cap.
TRANSFER_SIZES = (0, 1, 65535, 65536, 65537)


def prepare(directory):
    base = pathlib.Path(directory)
    public = base / "public"
    (public / "sub").mkdir(parents=True)
    (public / "empty").mkdir()
    (public / "a.txt").write_text("hello")
    os.utime(public / "a.txt", (1_700_000_000, 1_700_000_000))
    # One second before, at and after the Date supplied by /dated.
    for label, offset in DATE_OFFSETS:
        file = public / f"{label}.txt"
        file.write_bytes(b"date")
        modified = APP_DATE + offset
        os.utime(file, (modified, modified))
    for size in TRANSFER_SIZES:
        (public / f"boundary-{size}.bin").write_bytes(bytes(index % 251 for index in range(size)))
    (public / "sub" / "b.css").write_text("body{}")
    (public / "big.bin").write_bytes(os.urandom(1024) * (BIG_BYTES // 1024))
    outside = base / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret")
    (public / "link_in.txt").symlink_to("a.txt")
    (public / "link_sub").symlink_to("sub")
    (public / "link_out.txt").symlink_to(outside / "secret.txt")
    (public / "link_out_dir").symlink_to(outside)
    (public / "link_up.txt").symlink_to("../outside/secret.txt")
    (public / "sub" / "index.html").write_text("<p>index</p>")
    (public / "sub%2F").mkdir()
    (public / "sub%2F" / "index.html").write_text("literal")
    (public / "app.js").write_text("console.log(1)")
    (public / "app.js.br").write_bytes(b"brotli-bytes")
    (public / "app.js.gz").write_bytes(b"gzip-bytes")
    # A compressed variant alone cannot satisfy a request for the missing original.
    (public / "missing.txt.br").write_bytes(b"brotli-bytes")
    (public / "plain.css").write_text("p{}")
    return public


def check_answers(port, public, log):
    for size in TRANSFER_SIZES:
        path = f"/files/boundary-{size}.bin"
        status, _, length, body = fetch(port, path)
        check(f"transfer boundary {size}", (status, length, body),
              (200, str(size), (public / f"boundary-{size}.bin").read_bytes()))
    await_contract_markers(log, len(TRANSFER_SIZES))
    check("a file", fetch(port, "/files/a.txt"), (200, "text/plain; charset=utf-8", "5", b"hello"))
    check("HEAD", fetch(port, "/files/a.txt", "HEAD"), (200, "text/plain; charset=utf-8", "5", b""))
    check("a nested file", fetch(port, "/files/sub/b.css")[::3], (200, b"body{}"))
    check("the app's content-type", fetch(port, "/typed/a.txt")[1], "application/x-test")
    check("a link inside", fetch(port, "/files/link_in.txt")[::3], (200, b"hello"))
    check("a directory link inside", fetch(port, "/files/link_sub/b.css")[::3], (200, b"body{}"))
    for path in ("/files/missing.txt", "/files/", "/files/%2E%2E/outside/secret.txt",
                 "/files/sub/%2E%2E/%2E%2E/outside/secret.txt", "/files/%2Fetc%2Fhosts", "/files/link_out.txt",
                 "/files/link_out_dir/secret.txt", "/files/link_up.txt", "/files/a.txt%00.png"):
        status = fetch(port, path)[0]
        # The host refuses a target with an encoded `..`, `/`, or NUL (400)
        # before routing.
        if status not in (400, 404) or (status == 400 and "%" not in path):
            raise RuntimeError(f"{path}: expected 404, got {status}")
    check_keep_alive(port)


def check_keep_alive(port):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.connect()
        original = connection.sock
        for _ in range(3):
            connection.request("GET", "/files/a.txt")
            response = connection.getresponse()
            check("keep-alive", (response.status, response.read()), (200, b"hello"))
            check("original connection", connection.sock is original and not response.will_close, True)
    finally:
        connection.close()


def request(port, path, headers=None, method="GET"):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request(method, path, headers=headers or {})
        response = connection.getresponse()
        for name in ("date", "etag", "last-modified", "location", "content-range"):
            values = response.headers.get_all(name, [])
            if len(values) > 1:
                raise RuntimeError(f"{method} {path}: repeated {name}: {values}")
        fields = {k.lower(): v for k, v in response.getheaders()}
        if "vary" in fields:
            fields["vary"] = ", ".join(response.headers.get_all("vary"))
        return response.status, fields, response.read()
    finally:
        connection.close()


def check_http_features(port, request=request):
    """M22b: validators, conditional requests, ranges, directories, and
    precompressed files, for Files.serve and Reply.file alike."""
    # A response layer must preserve deferred work even without an Origin.
    allowed = "https://app.example"
    for origin in (None, allowed, "https://other.example"):
        for path, accepted, status, body in (
            ("files/a.txt", "identity", 200, b"hello"),
            ("files/missing.txt", "identity", 404, b""),
            ("stream", "identity", 200, b"stream"),
            ("gzip", "gzip", 200, b"finite"),
            ("gzip", "*;q=0", 406, b""),
        ):
            headers = {"Accept-Encoding": accepted}
            if origin:
                headers["Origin"] = origin
            code, fields, data = request(port, "/cors/" + path, headers)
            check("CORS status", code, status)
            check("CORS origin", fields.get("access-control-allow-origin"), allowed if origin == allowed else None)
            vary = {v.strip().lower() for v in fields.get("vary", "").split(",")}
            check("CORS vary", vary, {"origin", "accept-encoding"} if path == "gzip" else {"origin"})
            check("CORS coding", fields.get("content-encoding"), "gzip" if accepted == "gzip" else None)
            check("CORS body", gzip.decompress(data) if accepted == "gzip" else data, body)

    # A static encoded slash belongs to the route, even as a complete segment.
    for path in ("/manual/%2F", "/manual/chapter%2F", "/manual/chapter%2f"):
        status, headers, _ = request(port, path + "?x=1")
        location = headers.get("location")
        check("static directory redirect", (status, location), (301, path + "/?x=1"))
        check("follow static redirect", request(port, location)[::2], (200, b"<p>index</p>"))
    # File selection owns the redirect and range fields it generates.
    status, fields, _ = request(port, "/override/sub?q=1")
    check("replace redirect", (status, fields.get("location")), (301, "/override/sub/?q=1"))
    for start, expected in [(4, (206, "bytes 4-4/5")), (5, (416, "bytes */5")), (6, (416, "bytes */5"))]:
        status, fields, _ = request(port, "/override/a.txt", {"Range": f"bytes={start}-"})
        check("replace content range", (status, fields.get("content-range")), expected)
    # Middleware edits the handler view. Final negotiation uses the wire request.
    for headers, expected in [({}, (200, b"hello")), ({"Range": "bytes=1-2"}, (206, b"el")),
                              ({"If-None-Match": "*"}, (304, b"")), ({"Accept-Encoding": "*;q=0"}, (406, b""))]:
        status, fields, body = request(port, "/plain/a.txt", headers)
        check("handler view", fields.get("x-handler-saw"), "absent")
        check("file negotiation", (status, body), expected)
    for prefix in ("/serve", "/files"):
        status, headers, body = request(port, f"{prefix}/a.txt")
        check(f"{prefix}: 200", (status, body), (200, b"hello"))
        tag, modified = headers["etag"], headers["last-modified"]
        if not tag.startswith('W/"') or not modified.endswith(" GMT"):
            raise RuntimeError(f"{prefix}: validators {tag!r} {modified!r}")
        check(f"{prefix}: accept-ranges", headers.get("accept-ranges"), "bytes")
        check(f"{prefix}: If-None-Match", request(port, f"{prefix}/a.txt", {"If-None-Match": tag})[::2], (304, b""))
        check(f"{prefix}: If-None-Match among others", request(port, f"{prefix}/a.txt", {"If-None-Match": f'"x", {tag}'})[0], 304)
        for value in ('"x,*,y"', f'{tag}, *', f'{tag}, broken'):
            check(f"{prefix}: ignore nonmatching or malformed ETag list {value}",
                  request(port, f"{prefix}/a.txt", {"If-None-Match": value})[::2], (200, b"hello"))
        # Distinct dictionary keys send two instances of the same HTTP field.
        repeated = {"If-None-Match": '"other"', "if-none-match": tag}
        check(f"{prefix}: match in second field", request(port, f"{prefix}/a.txt", repeated)[::2], (304, b""))
        check(f"{prefix}: If-None-Match *", request(port, f"{prefix}/a.txt", {"If-None-Match": "*"})[0], 304)
        check(f"{prefix}: another ETag", request(port, f"{prefix}/a.txt", {"If-None-Match": '"x"'})[::2], (200, b"hello"))
        check(f"{prefix}: If-Modified-Since", request(port, f"{prefix}/a.txt", {"If-Modified-Since": modified})[0], 304)
        check(f"{prefix}: an older If-Modified-Since", request(port, f"{prefix}/a.txt", {"If-Modified-Since": "Thu, 01 Jan 1970 00:00:00 GMT"})[0], 200)
        for malformed in (modified.replace(":", "-", 1), "Fri, 31 Dec 9999 12:34:60 GMT"):
            check(f"{prefix}: ignore malformed date", request(port, f"{prefix}/a.txt", {"If-Modified-Since": malformed})[::2], (200, b"hello"))
        repeated_dates = {"If-Modified-Since": modified, "if-modified-since": modified}
        check(f"{prefix}: ignore repeated modification dates",
              request(port, f"{prefix}/a.txt", repeated_dates)[::2], (200, b"hello"))
        # If-None-Match decides when both are present.
        check(f"{prefix}: If-None-Match first", request(port, f"{prefix}/a.txt", {"If-None-Match": '"x"', "If-Modified-Since": modified})[0], 200)
        check(f"{prefix}: HEAD 304", request(port, f"{prefix}/a.txt", {"If-None-Match": tag}, "HEAD")[0], 304)

        for unit in ("bytes", "ByTeS"):
            status, headers, body = request(port, f"{prefix}/a.txt", {"Range": f"{unit}=1-3"})
            check(f"{prefix}: range unit {unit}", (status, body, headers.get("content-range"), headers.get("content-length")),
                  (206, b"ell", "bytes 1-3/5", "3"))
        check(f"{prefix}: a suffix range", request(port, f"{prefix}/a.txt", {"Range": "bytes=-2"})[::2], (206, b"lo"))
        check(f"{prefix}: an open range", request(port, f"{prefix}/a.txt", {"Range": "bytes=3-"})[::2], (206, b"lo"))
        status, headers, _ = request(port, f"{prefix}/a.txt", {"Range": "BYTES=9-"})
        check(f"{prefix}: an unsatisfiable range", (status, headers.get("content-range")), (416, "bytes */5"))
        for invalid in ("bytes=5-x", "bytes=5-4", "bytes=0-+1", "bytes=5-0x10",
                        b"\xc2\xa0bytes=0-1", b"bytes=0-1\xc2\xa0", b"bytes=5-\xc2\xa0"):
            status, headers, body = request(port, f"{prefix}/a.txt", {"Range": invalid})
            check(f"{prefix}: ignore {invalid}", (status, headers.get("content-range"), body), (200, None, b"hello"))
        status, headers, _ = request(port, f"{prefix}/a.txt", {"Range": "bytes=5-18446744073709551616"})
        check(f"{prefix}: valid range beyond EOF", (status, headers.get("content-range")), (416, "bytes */5"))
        check(f"{prefix}: several ranges", request(port, f"{prefix}/a.txt", {"Range": "bytes=0-0,2-2"})[::2], (200, b"hello"))
        for first in ("bytes=0-0", "bytes=5-"):
            status, headers, body = request(port, f"{prefix}/a.txt", {"Range": first, "range": "bytes=2-2"})
            check(f"{prefix}: repeated Range after {first}", (status, headers.get("content-range"), body), (200, None, b"hello"))
        check(f"{prefix}: If-Range with a weak date", request(port, f"{prefix}/a.txt", {"Range": "bytes=0-0", "If-Range": modified})[::2], (200, b"hello"))
        repeated_if_range = {"Range": "bytes=0-0", "If-Range": modified, "if-range": modified}
        status, headers, body = request(port, f"{prefix}/a.txt", repeated_if_range)
        check(f"{prefix}: repeated If-Range", (status, headers.get("content-range"), body), (200, None, b"hello"))
        status, headers, body = request(port, f"{prefix}/a.txt", {**repeated_if_range, "If-None-Match": tag})
        check(f"{prefix}: matching ETag precedes range processing", (status, headers.get("content-range"), body), (304, None, b""))
        check(f"{prefix}: If-Range with the weak ETag", request(port, f"{prefix}/a.txt", {"Range": "bytes=0-0", "If-Range": tag})[::2], (200, b"hello"))
        check(f"{prefix}: a range of HEAD", request(port, f"{prefix}/a.txt", {"Range": "bytes=0-0"}, "HEAD")[0], 200)

        for suffix in ("", "%2F", "%2f", "%252F"):
            status, headers, _ = request(port, f"{prefix}/sub{suffix}?x=1")
            name = "sub%252F" if suffix == "%252F" else "sub"
            location = headers.get("location")
            check(f"{prefix}: directory redirect {suffix}", (status, location), (301, f"{prefix}/{name}/?x=1"))
            expected = b"literal" if suffix == "%252F" else b"<p>index</p>"
            check(f"{prefix}: follow redirect {suffix}", request(port, location)[::2], (200, expected))
        status, headers, body = request(port, f"{prefix}/sub/")
        check(f"{prefix}: a directory's index", (status, headers.get("content-type"), body), (200, "text/html; charset=utf-8", b"<p>index</p>"))
        check(f"{prefix}: a directory without an index", request(port, f"{prefix}/empty/")[0], 404)

    # Redirects and failed lookups precede both validator replacement and variant selection.
    for prefix, tag, modified in (("/typed", '"app"', "Thu, 01 Jan 1970 00:00:00 GMT"),
                                  ("/pre", None, None)):
        for path, expected in (("/sub", 301), ("/missing.txt", 404), ("/empty/", 404)):
            status, headers, body = request(port, prefix + path, {"Accept-Encoding": "br", "If-None-Match": '"app"'})
            check(f"{prefix}{path} before file selection",
                  (status, headers.get("etag"), headers.get("last-modified"), headers.get("vary"),
                   headers.get("location"), body),
                  (expected, tag, modified, None, f"{prefix}/sub/" if expected == 301 else None, b""))

    # Following the redirect selects the index even when no compressed variant exists.
    status, headers, body = request(port, "/pre/sub/", {"Accept-Encoding": "br"})
    check("precompressed root falls back to the original index",
          (status, headers.get("vary"), headers.get("content-encoding"), body),
          (200, "accept-encoding", None, b"<p>index</p>"))

    date = formatdate(APP_DATE, usegmt=True)
    status, headers, body = request(port, "/dated/a.txt")
    check("earlier application Date caps Last-Modified",
          (status, headers.get("date"), headers.get("last-modified"), body), (200, date, date, b"hello"))
    for label, offset in DATE_OFFSETS:
        path = f"/dated/{label}.txt"
        status, headers, body = request(port, path)
        modified = formatdate(APP_DATE + min(offset, 0), usegmt=True)
        check(f"padded Date at offset {offset}",
              (status, headers.get("date"), headers.get("last-modified"), body), (200, date, modified, b"date"))
        # Conditional requests still compare against the file's actual timestamp.
        status, headers, body = request(port, path, {"If-Modified-Since": date})
        check(f"revalidation at offset {offset}",
              (status, headers.get("date"), headers.get("last-modified"), body),
              (304 if offset <= 0 else 200, date, modified, b"" if offset <= 0 else b"date"))
    status, headers, body = request(port, "/dated/missing.txt")
    check("padded Date on a missing file", (status, headers.get("date"), body), (404, date, b""))

    # The same file must send and evaluate the same validators despite app headers.
    _, original, _ = request(port, "/files/a.txt")
    tag, modified = original["etag"], original["last-modified"]
    for method, conditions, expected, content in (
        ("GET", {}, 200, b"hello"),
        ("HEAD", {}, 200, b""),
        ("GET", {"Range": "bytes=1-3"}, 206, b"ell"),
        ("GET", {"If-None-Match": tag}, 304, b""),
        ("GET", {"If-Modified-Since": modified}, 304, b""),
        ("GET", {"If-None-Match": '"app"'}, 200, b"hello"),
        ("GET", {"If-Modified-Since": "Thu, 01 Jan 1970 00:00:00 GMT"}, 200, b"hello"),
    ):
        status, headers, body = request(port, "/typed/a.txt", conditions, method)
        check(f"file validators for {method} {conditions}",
              (status, body, headers.get("etag"), headers.get("last-modified"), headers.get("content-type")),
              (expected, content, tag, modified, "application/x-test"))

    status, headers, _ = request(port, "/typed/a.txt", {"Range": "bytes=5-"})
    check("unsatisfiable range omits app validators",
          (status, headers.get("etag"), headers.get("last-modified")), (416, None, None))

    for accept, body, coding in (("br, gzip", b"brotli-bytes", "br"), ("gzip", b"gzip-bytes", "gzip"),
                                 ("br;q=0, gzip", b"gzip-bytes", "gzip"), ("identity", b"console.log(1)", None),
                                 ("", b"console.log(1)", None)):
        status, headers, received = request(port, "/pre/app.js", {"Accept-Encoding": accept} if accept else {})
        check(f"precompressed for {accept!r}",
              (status, received, headers.get("content-encoding"), headers.get("content-type"), headers.get("vary")),
              (200, body, coding, "text/javascript; charset=utf-8", "accept-encoding"))
    for first, second, coding, body in (("*", "br;q=0", "gzip", b"gzip-bytes"),
                                        ("gzip", "br", "br", b"brotli-bytes")):
        status, headers, received = request(port, "/pre/app.js", {"Accept-Encoding": first, "accept-encoding": second})
        check("precompressed variant across field lines", (status, headers.get("content-encoding"), received), (200, coding, body))
    status, headers, received = request(port, "/pre/plain.css", {"Accept-Encoding": "br"})
    check("no precompressed file", (status, received, headers.get("content-encoding"), headers.get("vary")), (200, b"p{}", None, "accept-encoding"))
    status, headers, _ = request(port, "/pre/app.js", {"Accept-Encoding": "br"})
    check("the precompressed file's own ETag", headers["etag"].endswith('-br"'), True)
    status, cached, body = request(port, "/pre/app.js", {"Accept-Encoding": "br", "If-None-Match": headers["etag"]})
    check("revalidate the precompressed representation",
          (status, cached.get("vary"), cached.get("etag"), body), (304, "accept-encoding", headers["etag"], b""))
    for path, coding, size, vary in (("/pre/app.js", "br", len(b"brotli-bytes"), "accept-encoding"),
                                     ("/pre/app.js", "gzip", len(b"gzip-bytes"), "accept-encoding"),
                                     ("/pre/app.js", "identity", len(b"console.log(1)"), "accept-encoding"),
                                     ("/serve/app.js", "identity", len(b"console.log(1)"), None)):
        status, headers, body = request(port, path, {"Accept-Encoding": coding, "Range": f"bytes={size}-"})
        check(f"range at EOF for {path} with {coding}",
              (status, headers.get("content-range"), headers.get("vary"), headers.get("content-encoding"), body),
              (416, f"bytes */{size}", vary, None, b""))
    check("without precompressed files, no Vary", request(port, "/serve/app.js", {"Accept-Encoding": "br"})[1].get("vary"), None)


def check_big(port, worker, public):
    before = resident_kib(worker)
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    connection.request("GET", "/files/big.bin")
    response = connection.getresponse()
    check("big: Content-Length", response.getheader("Content-Length"), str(BIG_BYTES))
    received = bytearray()
    peak = before
    while True:
        part = response.read(1024 * 1024)
        if not part:
            break
        received.extend(part)
        peak = max(peak, resident_kib(worker))
    connection.close()
    expected = (public / "big.bin").read_bytes()
    if bytes(received) != expected:
        first = next((index for index, (a, b) in enumerate(zip(received, expected)) if a != b), min(len(received), len(expected)))
        raise RuntimeError(f"big: {len(received)} bytes received, they differ from byte {first}")
    grown = (peak - before) / 1024
    if grown > 16:
        raise RuntimeError(f"big: a 32 MiB file grew the worker by {grown:.1f} MiB")


def start_file(stack, port):
    client = stack.enter_context(socket.create_connection(("127.0.0.1", port), timeout=10))
    client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    client.sendall(b"GET /files/big.bin HTTP/1.1\r\nHost: x\r\n\r\n")
    response = stack.enter_context(http.client.HTTPResponse(client))
    response.begin()
    check("interrupted file", (response.status, response.length), (200, BIG_BYTES))
    check("first file byte", len(response.read(1)), 1)


def check_slow_reader(port, worker, target):
    """Clients that take a big file and do not read: other requests go on."""
    with ExitStack() as stack:
        for _ in range(8):
            start_file(stack, port)
        time.sleep(0.3)
        for _ in range(5):
            started = time.monotonic()
            check("quick", fetch(port, "/quick")[::3], (200, b"quick"))
            elapsed = time.monotonic() - started
            if elapsed > 0.5:
                raise RuntimeError(f"a request took {elapsed:.2f} s beside clients that do not read")
        if not has_open_file(worker, target):
            raise RuntimeError("no pending file transfer during quick requests")


def has_open_file(worker, target):
    if platform.system() == "Linux":
        for fd in pathlib.Path(f"/proc/{worker}/fd").iterdir():
            try:
                if fd.samefile(target):
                    return True
            except FileNotFoundError:
                continue
        return False
    names = subprocess.check_output(["lsof", "-nP", "-p", str(worker), "-Fn"], text=True)
    return f"n{target.resolve()}" in names.splitlines()


def check_no_open_files(port, worker, target):
    """Clients that go half way leave no file open."""
    baseline = open_files(worker)
    for _ in range(20):
        with ExitStack() as stack:
            start_file(stack, port)
    deadline = time.monotonic() + 5
    while True:
        count = open_files(worker)
        still_open = has_open_file(worker, target)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError(f"{target} open={still_open}, files left open: {count} descriptors, {baseline} before")
        if not still_open and count <= baseline + 2:
            break
        time.sleep(min(0.1, remaining))


def check_same_second_update(port, public):
    path = "/files/update.txt"
    file = public / "update.txt"
    second = 1_700_000_000_000_000_000
    file.write_bytes(b"AAAAAA")
    os.utime(file, ns=(second, second))
    original = file.stat()
    status, old, body = request(port, path, {})
    check("before update", (status, body), (200, b"AAAAAA"))

    file.write_bytes(b"BBBBBB")
    os.utime(file, ns=(second, second + 1))
    date = old["last-modified"]
    status, current, body = request(port, path, {"If-None-Match": old["etag"]})
    partial, headers, part = request(port, path, {"Range": "bytes=0-0", "If-Range": date})
    check("same second, same size", (current["last-modified"], current["etag"] != old["etag"],
          status, body, partial, headers.get("content-range"), part),
          (date, True, 200, b"BBBBBB", 200, None, b"BBBBBB"))
    check("current tag", request(port, path, {"If-None-Match": current["etag"]})[::2], (304, b""))
    check("modified after the whole second", request(port, path, {"If-Modified-Since": date})[::2],
          (200, b"BBBBBB"))

    # Restore the original mtime so only ctime distinguishes the two versions.
    # A filesystem clock tick can span several writes.
    deadline = time.monotonic() + 2
    while True:
        os.utime(file, ns=(second, second))
        restored = file.stat()
        if restored.st_ctime_ns != original.st_ctime_ns:
            break
        if time.monotonic() >= deadline:
            raise RuntimeError("filesystem ctime did not advance after restoring mtime")
        time.sleep(0.01)
    check("restored mtime", restored.st_mtime_ns, original.st_mtime_ns)
    status, headers, body = request(port, path, {"If-None-Match": old["etag"]})
    check("changed file with restored mtime", (status, headers["etag"] != old["etag"], body),
          (200, True, b"BBBBBB"))


def check_historical_validators(port, public):
    file = public / "historical.txt"
    file.write_bytes(b"date")
    future = int(time.time()) + 86400
    os.utime(file, (future, future))
    started = int(time.time())
    status, fields, body = request(port, "/files/historical.txt")
    check("future mtime response", (status, body), (200, b"date"))
    # The file handler and the HTTP encoder can sample different seconds.
    modified = parsedate_to_datetime(fields["last-modified"]).timestamp()
    sent = parsedate_to_datetime(fields["date"]).timestamp()
    check("future mtime", started <= modified <= sent <= int(time.time()), True)
    os.utime(file, (784111777, 784111777))
    for date in ("Sunday, 06-Nov-94 08:49:37 GMT", "Sun Nov  6 08:49:37 1994"):
        check(date, request(port, "/files/historical.txt", {"If-Modified-Since": date})[0], 304)
    tag = None
    previous_date = None
    for modified, content in ((-2, b"a"), (-1, b"b"), (0, b"c"), (1, b"d")):
        file.write_bytes(content)
        os.utime(file, (modified, modified))
        status, headers, body = request(port, "/files/historical.txt", {"If-None-Match": tag} if tag else {})
        check(f"changed file at timestamp {modified}", (status, body), (200, content))
        date = headers["last-modified"]
        check(f"Last-Modified at timestamp {modified}", date, formatdate(modified, usegmt=True))
        if previous_date is not None:
            check("changed file since previous date",
                  request(port, "/files/historical.txt", {"If-Modified-Since": previous_date})[::2], (200, content))
        check("unchanged file since current date",
              request(port, "/files/historical.txt", {"If-Modified-Since": date})[::2], (304, b""))
        previous_date = date
        tag = headers["etag"]
        check(f"unchanged file at timestamp {modified}",
              request(port, "/files/historical.txt", {"If-None-Match": tag})[::2], (304, b""))


def run_checks(server, port, public, output):
    workers = children(server.pid)
    check_answers(port, public, output)
    print("files, HEAD, links, and paths out of the root: PASS")
    check_same_second_update(port, public)
    check_http_features(port)
    check_historical_validators(port, public)
    for prefix in ("/serve", "/files"):
        check("path with parent segment", request(port, f"{prefix}/link_sub/../outside/")[0] in (400, 404), True)
    print("validators, conditional requests, ranges, directories, precompressed files: PASS")
    check_big(port, workers[0], public)
    print("a 32 MiB file: PASS")
    check_slow_reader(port, workers[0], public / "big.bin")
    print("clients that do not read: PASS")
    moved = public.rename(public.with_name("renamed"))
    public.mkdir()
    (public / "a.txt").write_text("replacement")
    for prefix in ("/serve", "/files"):
        for filename in ("a.txt", "link_in.txt"):
            check(f"{prefix}: opened root after rename, {filename}",
                  fetch(port, f"{prefix}/{filename}")[::3], (200, b"hello"))
    (public / "a.txt").unlink()
    public.rmdir()
    moved.rename(public)
    print("opened root after rename: PASS")
    check_no_open_files(port, workers[0], public / "big.bin")
    print("clients that go half way: PASS")
    if stop(server) != 0:
        raise RuntimeError(f"server shutdown returned {server.returncode}")


def main(executable):
    with tempfile.TemporaryDirectory() as directory:
        from http2_files import verify as verify_http2, verify_quota

        public = prepare(directory)
        config = pathlib.Path(directory) / "config"
        config.mkdir()
        (config / "local.toml").write_text("")
        with tempfile.TemporaryFile() as output:
            server = subprocess.Popen([executable], cwd=directory, stdout=subprocess.PIPE, stderr=output,
                                      text=True, start_new_session=True)
            try:
                port = read_port(server)
                ready_workers(server)
                run_checks(server, port, public, output)
            except Exception:
                output.seek(0)
                sys.stderr.write(output.read().decode(errors="replace")[-4000:])
                raise
            finally:
                if server.poll() is None:
                    server.kill()
                    server.wait(timeout=6)
        for single_writer in (False, True):
            (config / "local.toml").write_text(f"http2 = true\nsingle_writer = {str(single_writer).lower()}\n")
            with tempfile.TemporaryFile(mode="w+") as log, subprocess.Popen(
                [executable], cwd=directory, stdout=subprocess.PIPE, stderr=log, text=True, start_new_session=True
            ) as server:
                try:
                    try:
                        port = read_port(server)
                        worker = ready_workers(server)[0]
                        if single_writer:
                            verify_quota(port, worker, open_files)
                        else:
                            verify_http2(port, public, check_http_features, TRANSFER_SIZES, log)
                    finally:
                        status = stop(server)
                    check("HTTP/2 server exit status", status, 0)
                    if single_writer:
                        log.seek(0)
                        entries = [json.loads(line) for line in log if line.startswith("{")]
                        reset_file = [entry for entry in entries if entry.get("path") == "/files/big.bin"]
                        check("reset file access log", [(e.get("route"), e["outcome"]) for e in reset_file],
                              [("/files/{*path}", "client_closed")])
                except Exception:
                    mode = "single writer" if single_writer else "normal file serving"
                    log.seek(0)
                    print(f"HTTP/2 {mode} server log:\n{log.read()[-4000:]}", file=sys.stderr)
                    raise
        # A root that cannot be opened stops startup.
        (pathlib.Path(directory) / "public").rename(pathlib.Path(directory) / "elsewhere")
        check_missing_root(executable, directory)
        print("a missing root stops startup: PASS")


def check_missing_root(executable, directory):
    with subprocess.Popen([executable], cwd=directory, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, start_new_session=True) as server:
        try:
            output, error = server.communicate(timeout=30)
        finally:
            stop(server)
        if output.strip() or server.returncode == 0 or "public cannot be opened" not in error:
            raise RuntimeError(f"startup without public: {server.returncode} {output!r} {error!r}")


if __name__ == "__main__":
    main(sys.argv[1])
