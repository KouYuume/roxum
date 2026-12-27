#!/usr/bin/env python3
"""M22c and M22d: response bodies compressed with gzip by Compression.layer.

Checks which responses are compressed, that they decompress to the body
the app gave, `Vary`, `HEAD`, and that `q=0` and a missing
`Accept-Encoding` get the body as it is; that a body written as it
goes arrives part by part, a file is compressed whole but not for a range,
and a stream that ends on a drain still ends its gzip stream.
"""
import gzip
import http.client
import os
import pathlib
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import zlib

from h2.events import StreamReset

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "tests" / "support"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "files"))
from http2_files import FileClient  # noqa: E402
from roxum_process import DrainConnection, await_contract_markers, check_contract_markers, read_port, ready_workers, stop  # noqa: E402


def check(label, actual, expected):
    if actual != expected:
        raise RuntimeError(f"{label}: expected {expected!r}, got {actual!r}")


def request(port, path, headers=None, method="GET"):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        if headers:
            connection.request(method, path, headers=headers)
        else:
            connection.putrequest(method, path, skip_accept_encoding=True)
            connection.endheaders()
        response = connection.getresponse()
        if len(response.headers.get_all("etag", [])) > 1:
            raise RuntimeError(f"{method} {path}: repeated ETag")
        fields = {k.lower(): v for k, v in response.getheaders()}
        if "vary" in fields:
            fields["vary"] = response.getheader("vary")
        return response.status, fields, response.read()
    finally:
        connection.close()


GZIP = {"Accept-Encoding": "gzip, br"}
STREAM_BODY = b"".join(b"part %d " % n + b"of a stream that compresses well. " * 8 + b"\n" for n in range(1, 4))
PACKED_BODY = b"0123456789abcdefghijklmnopqrstuvwxyz" * 4
TAGGED_BODY = b"01234567" * 16


def check_streams(port):
    """A written body: each part arrives compressed before the next is
    written; SSE is left as it is."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    started = time.monotonic()
    connection.request("GET", "/stream", headers=GZIP)
    response = connection.getresponse()
    check("stream: head", (response.status, response.getheader("content-encoding"), response.getheader("content-length"),
                           response.getheader("vary")), (200, "gzip", None, "accept-encoding"))
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
    text = b""
    while b"part 1" not in text:
        part = response.read1(65536)
        if not part:
            raise RuntimeError("stream: ended before its first part")
        text += decoder.decompress(part)
    if time.monotonic() - started > 0.25:
        raise RuntimeError("stream: the first part waited for the next")
    rest = response.read()
    text += decoder.decompress(rest)
    connection.close()
    if not decoder.eof or text != STREAM_BODY:
        raise RuntimeError(f"stream: decompressed {text!r}")
    check("stream: bytes after gzip", decoder.unused_data, b"")
    status, headers, body = request(port, "/stream")
    check("stream without gzip", (status, headers.get("content-encoding"), headers.get("vary"), body),
          (200, None, "accept-encoding", STREAM_BODY))
    status, headers, body = request(port, "/events", GZIP)
    check("SSE", (status, headers.get("content-encoding"), body), (200, None, STREAM_BODY))


def check_variant_fallback(port, request, page, dynamic_gzip):
    # No .gz sibling exists. File selection and the compression layer both negotiate.
    for accepted in ("identity", "gzip"):
        status, headers, body = request(port, "/pre/page.html", {"accept-encoding": accepted})
        encoding = "gzip" if dynamic_gzip and accepted == "gzip" else None
        check(f"variant fallback for {accepted}", (status, headers.get("vary"), headers.get("content-encoding")),
              (200, "accept-encoding", encoding))
        check("fallback body", gzip.decompress(body) if encoding else body, page)


def check_etags(port, send, stream_gzip):
    # HEAD describes the same representation as GET. HTTP/2 streams stay uncompressed.
    for path, tag, can_gzip in (("/etag", '"one"', True), ("/etag/weak", 'W/"two"', True),
                                ("/etag/nested", '"one"', True), ("/etag/stream", '"one"', stream_gzip)):
        for accept in ("identity", "gzip"):
            compressed = can_gzip and accept == "gzip"
            expected_tag = 'W/"one"' if compressed and tag == '"one"' else tag
            for method in ("GET", "HEAD"):
                status, headers, body = send(port, path, {"accept-encoding": accept}, method)
                check(f"{method} {path} with {accept}",
                      (status, headers.get("etag"), headers.get("content-encoding"), headers.get("vary")),
                      (200, expected_tag, "gzip" if compressed else None, "accept-encoding"))
                decoded = gzip.decompress(body) if compressed and method == "GET" else body
                check(f"{method} {path} body with {accept}", decoded, TAGGED_BODY if method == "GET" else b"")

    # The application supplied the tag for the already encoded representation.
    status, headers, _ = send(port, "/encoded", GZIP)
    check("pre-encoded tag", (status, headers.get("content-encoding"), headers.get("etag")), (200, "br", '"one"'))


def check_negotiation(port, send, page_size):
    # A handler has already sliced the representation. The range describes
    # these exact bytes, even when the client also accepts gzip.
    partial = (206, "bytes 0-63/128", b"01234567" * 8)
    refused = (406, None, b"")
    for path in ("/partial", "/stream/206"):
        for accept, expected in (("identity", partial), ("gzip", partial),
                                 ("gzip, identity;q=0", refused), ("*;q=0", refused)):
            status, headers, body = send(port, path, {"accept-encoding": accept, "range": "bytes=0-63"})
            check(f"{path} with {accept}", (status, headers.get("content-range"), body), expected)
            if status == 206:
                check(f"{path} partial tag with {accept}", headers.get("etag"), '"one"')
            check(f"{path} headers with {accept}",
                  (headers.get("content-encoding"), headers.get("vary"), headers.get("x-test")),
                  (None, "accept-encoding", "kept"))

    # Multipart 206 responses carry Content-Range only inside each part.
    multipart = (b"--roxum\r\nContent-Type: text/plain\r\nContent-Range: bytes 0-1/128\r\n\r\n01\r\n"
                 b"--roxum\r\nContent-Type: text/plain\r\nContent-Range: bytes 126-127/128\r\n\r\n67\r\n"
                 b"--roxum--\r\n")
    status, headers, body = send(port, "/multipart", {"accept-encoding": "gzip", "range": "bytes=0-1,126-127"})
    check("multipart ranges", (status, headers.get("content-type"), headers.get("content-range"), body),
          (206, "multipart/byteranges; boundary=roxum", None, multipart))
    check("multipart coding", (headers.get("content-encoding"), headers.get("vary")), (None, "accept-encoding"))

    # A handler that ignores Range can still compress the whole representation.
    status, headers, body = send(port, "/large", {"accept-encoding": "gzip", "range": "bytes=0-63"})
    check("whole response to a range request", (status, headers.get("content-encoding"), gzip.decompress(body)),
          (200, "gzip", b"roxum compresses this line. " * 16))

    # Statuses that forbid a body skip negotiation even if no coding is acceptable.
    for code in (204, 205, 304):
        for accept in ("gzip", "*;q=0", "gzip, identity;q=0"):
            status, headers, body = send(port, f"/stream/{code}", {"accept-encoding": accept})
            check(f"stream {code} with {accept}",
                  (status, headers.get("content-encoding"), headers.get("vary"), body),
                  (code, None, None, b""))

        # The file is nonempty. Only 205 must explicitly signal zero length.
        for accept in ("gzip", "*;q=0", "identity"):
            status, headers, body = send(port, f"/file-{code}", {"accept-encoding": accept})
            check(f"file {code} with {accept}",
                  (status, headers.get("content-length"), headers.get("content-encoding"), headers.get("vary"), body),
                  (code, "0" if code == 205 else None, None, "origin", b""))

    # Both outcomes depend on Accept-Encoding. Neither describes the original file.
    for accept, expected in (("*;q=0", 406), ("identity", 416)):
        fields = {"accept-encoding": accept, "range": f"bytes={page_size}-"}
        status, headers, body = send(port, "/marked", fields)
        check(f"file error headers for {accept}",
              (status, headers.get("vary"), headers.get("etag"), headers.get("last-modified"),
               headers.get("x-test"), headers.get("content-range"), body),
              (expected, "accept-encoding", None, None, "kept",
               f"bytes */{page_size}" if expected == 416 else None, b""))

    # Only SP and HTAB around the media type preserve the compression exclusion.
    for prefix, media in (("/events", "text/event-stream"), ("/grpc", "application/grpc")):
        status, headers, body = send(port, prefix + "-ows", {"accept-encoding": "gzip"})
        check(f"{media} with field whitespace",
              (status, headers.get("content-encoding"), headers.get("vary"), body),
              (200, None, None, TAGGED_BODY))
        status, headers, body = send(port, prefix + "-nbsp", {"accept-encoding": "gzip"})
        # http.client decodes field bytes as Latin-1, FileClient as UTF-8.
        content_type = headers["content-type"].encode("latin1" if send is request else "utf-8")
        check(f"{media} with a trailing NBSP",
              (status, content_type, headers.get("content-encoding"), headers.get("vary")),
              (200, media.encode() + b"\xc2\xa0", "gzip", "accept-encoding"))
        check(f"{media} gzip payload", gzip.decompress(body), TAGGED_BODY)

    for path in ("/json", "/events-x", "/grpcatalog", "/events-nbsp", "/grpc-nbsp",
                 "/stream", "/file/page.html", "/pre/page.html"):
        for fields in ({"accept-encoding": "br, identity;q=0"}, {"accept-encoding": "*;q=0"},
                       {"accept-encoding": "gzip;q=0", "Accept-Encoding": "identity;q=0"}):
            status, headers, body = send(port, path, fields)
            check(f"{path} has no acceptable coding for {fields}",
                  (status, headers.get("vary"), headers.get("content-encoding"), headers.get("etag"), body),
                  (406, "accept-encoding", None, None, b""))

    for size in (31, 32, 33):
        status, headers, body = send(port, f"/file/{size}.txt", {"accept-encoding": "*;q=0"})
        expected = (406, "accept-encoding", b"") if size > 32 else (200, None, b"x" * size)
        check(f"identity refusal at {size} bytes", (status, headers.get("vary"), body), expected)

    for path in ("/small", "/image", "/svg-extra", "/grpc", "/plain"):
        status, headers, _ = send(port, path, {"accept-encoding": "*;q=0"})
        check(f"{path} remains outside negotiation", (status, headers.get("vary")), (200, None))

    for accept, encoding in (("gzip, identity;q=0", "gzip"), ("*;q=0, identity;q=0.001", None)):
        status, headers, body = send(port, "/large", {"accept-encoding": accept})
        check(f"explicitly accepted coding for {accept}",
              (status, headers.get("content-encoding"), gzip.decompress(body) if encoding else body),
              (200, encoding, b"roxum compresses this line. " * 16))

    status, headers, body = send(port, "/json", {"accept-encoding": "*;q=0"}, "HEAD")
    check("HEAD refusal", (status, headers.get("vary"), body), (406, "accept-encoding", b""))

    # Neither dynamic nor precompressed gzip matches a token containing NBSP.
    for coding in (b"\xc2\xa0gzip", b"gzip\xc2\xa0"):
        for path in ("/large", "/pre/packed.html"):
            status, headers, body = send(port, path, {"accept-encoding": coding + b", identity;q=0"})
            check(f"{path} rejects {coding!r}", (status, headers.get("content-encoding"), body), (406, None, b""))

    # An accepted sibling remains available even when dynamic gzip is unavailable.
    status, headers, body = send(port, "/pre/packed.html", {"accept-encoding": "gzip, identity;q=0"})
    check("precompressed gzip", (status, headers.get("content-encoding"), gzip.decompress(body)),
          (200, "gzip", PACKED_BODY))
    # The range is selected from the encoded file itself.
    encoded = body
    status, headers, body = send(port, "/pre/packed.html", {"accept-encoding": "gzip, identity;q=0", "range": "bytes=0-1"})
    check("precompressed range", (status, headers.get("content-encoding"), headers.get("content-range"), body),
          (206, "gzip", f"bytes 0-1/{len(encoded)}", encoded[:2]))


def check_files(port, public):
    page = (public / "page.html").read_bytes()
    check_etags(port, request, stream_gzip=True)
    check_negotiation(port, request, len(page))
    check_variant_fallback(port, request, page, dynamic_gzip=True)
    for path, expected in (("/file/page.html", page), ("/stream", STREAM_BODY)):
        status, headers, body = request(port, path, {"accept-encoding": "gzip, identity;q=0"})
        check(f"HTTP/1 gzip-only {path}", (status, headers.get("content-encoding")), (200, "gzip"))
        check(f"HTTP/1 gzip-only body {path}", gzip.decompress(body), expected)
    status, headers, body = request(port, "/file/page.html", GZIP)
    check("file: compressed", (status, headers.get("content-encoding"), headers.get("content-length"), headers.get("vary")),
          (200, "gzip", None, "accept-encoding"))
    check("file: decompresses", gzip.decompress(body), page)
    if len(body) * 4 > len(page):
        raise RuntimeError(f"file: {len(body)} compressed bytes of {len(page)}")
    check("file: as it is without gzip", request(port, "/file/page.html")[::2], (200, page))
    for name, method, request_headers, validator, vary in (
        ("page.html", "GET", GZIP, "If-None-Match", "accept-encoding"),
        ("page.html", "HEAD", {}, "If-Modified-Since", "accept-encoding"),
        ("page.html", "GET", {**GZIP, "Range": "bytes=invalid"}, "If-None-Match", "accept-encoding"),
        ("tiny.txt", "GET", GZIP, "If-None-Match", None),
        ("photo.png", "GET", GZIP, "If-None-Match", None),
    ):
        path = f"/file/{name}"
        status, original, _ = request(port, path, request_headers, method)
        check(f"{method} {name} {request_headers} before revalidation", (status, original.get("vary")), (200, vary))
        value = original["etag" if validator == "If-None-Match" else "last-modified"]
        status, cached, body = request(port, path, {**request_headers, validator: value}, method)
        check(f"{method} {name} {request_headers} revalidated with {validator}",
              (status, cached.get("vary"), cached.get("etag"), cached.get("content-encoding"), body),
              (304, vary, original["etag"], None, b""))
    status, headers, body = request(port, "/file/page.html", GZIP, "HEAD")
    check("file: HEAD", (status, headers.get("content-encoding"), body), (200, "gzip", b""))
    status, headers, body = request(port, "/file/page.html", {**GZIP, "Range": "bytes=0-9"})
    check("file: a range is not compressed", (status, headers.get("content-encoding"), headers.get("vary"), body),
          (206, None, "accept-encoding", page[:10]))
    for extra in ({"range": "bytes=0-9"}, {"Range": "bytes=0-9", "range": "bytes=10-19"},
                  {"range": "bytes=invalid"}, {"range": f"bytes={len(page)}-"},
                  {"range": "bytes=0-9", "if-none-match": headers["etag"]}):
        refused = {"accept-encoding": "gzip, identity;q=0", **extra}
        status, fields, body = request(port, "/file/page.html", refused)
        check(f"HTTP/1 refuses identity before processing {extra}",
              (status, fields.get("vary"), fields.get("etag"), fields.get("content-range"), body),
              (406, "accept-encoding", None, None, b""))
    status, headers, body = request(port, "/file/page.html", {**GZIP, "Range": "bytes=0-9", "range": "bytes=10-19"})
    check("file: repeated ranges return the uncompressed file",
          (status, headers.get("content-encoding"), headers.get("content-range"), body), (200, None, None, page))
    # A whole stream can still use gzip when its handler ignores Range.
    status, headers, body = request(port, "/stream", {**GZIP, "Range": "bytes=0-9"})
    check("stream ignores range", (status, headers.get("content-encoding"), gzip.decompress(body)),
          (200, "gzip", STREAM_BODY))
    check("file: an image", request(port, "/file/photo.png", GZIP)[1].get("content-encoding"), None)
    check("file: 32 bytes or less", request(port, "/file/tiny.txt", GZIP)[1].get("content-encoding"), None)


def check_reset_before_headers(client, path, fields, method="GET"):
    stream = client.send(path, fields, method)
    while True:
        for event in client.receive():
            if getattr(event, "stream_id", None) == stream:
                if not isinstance(event, StreamReset):
                    raise RuntimeError(f"{method} {path} with {fields}: expected reset before headers, got {type(event).__name__}")
                return


def check_trailer_negotiation(port, client=None):
    # Accepted codings preserve the trailer, which HTTP/1 and HTTP/2 HEAD reject.
    path = "/etag/trailer/1"
    for accept in ("identity", "gzip"):
        fields = {"accept-encoding": accept}
        if client is None:
            for method in ("GET", "HEAD"):
                check(f"HTTP/1 {method} {path} with {accept}", request(port, path, fields, method)[0], 500)
        else:
            check_reset_before_headers(client, path, fields, "HEAD")

    for method in ("GET", "HEAD"):
        fields = {"accept-encoding": "*;q=0"}
        if client is None:
            status, headers, body = request(port, path, fields, method)
        else:
            status, headers, body, trailers = client.request_with_trailers(port, path, fields, method)
            check(f"HTTP/2 {method} {path} refused trailers", trailers, [])
        check(f"{method} {path} refused before trailer validation",
              (status, headers.get("vary"), headers.get("content-encoding"), body),
              (406, "accept-encoding", None, b""))


def check_trailing_etags(port, client):
    # The trailer budget counts the name, value and 32 bytes per field.
    # Exercise an empty tag, an ordinary tag and both sides of each coding's limit.
    limit = 16 * 1024
    maximum = limit - 32 - len("etag") - len('""')
    for length in (0, 1, 3, *range(maximum - 3, maximum + 2)):
        path = f"/etag/trailer/{length}"
        opaque = "x" * length
        for accept, encoding, prefix in (("identity", None, ""), ("gzip", "gzip", "W/")):
            fields = {"accept-encoding": accept}
            if length + len(prefix) > maximum:
                check_reset_before_headers(client, path, fields)
                continue
            status, headers, body, trailers = client.request_with_trailers(port, path, fields)
            tag = f'{prefix}"{opaque}"'
            check(f"{path} with {accept}",
                  (status, headers.get("content-encoding"), headers.get("etag"), trailers),
                  (200, encoding, None, [("etag", tag)]))
            check(f"{path} body with {accept}", gzip.decompress(body) if encoding else body, TAGGED_BODY)


def check_http2(executable, public):
    """Only finite bodies can use dynamic gzip on HTTP/2."""
    directory = public.parent
    (directory / "config" / "local.toml").write_text("http2 = true\n")
    with tempfile.TemporaryFile() as log:
        check_http2_responses(executable, directory, public, log)


def check_http2_responses(executable, directory, public, log):
    server = subprocess.Popen([executable], cwd=directory, stdout=subprocess.PIPE, stderr=log, text=True, start_new_session=True)
    try:
        port = read_port(server)
        with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
            client = FileClient(sock)
            request_h2 = client.request
            page = (public / "page.html").read_bytes()
            check_etags(port, request_h2, stream_gzip=False)
            check_trailing_etags(port, client)
            check_trailer_negotiation(port, client)
            check_negotiation(port, request_h2, len(page))
            check_variant_fallback(port, request_h2, page, dynamic_gzip=False)

            def check_fallback(path, expected):
                for accept in ("gzip, identity;q=0", "gzip, *;q=0"):
                    status, headers, body = request_h2(port, path, {"accept-encoding": accept})
                    check(f"HTTP/2 {path} refuses identity via {accept}",
                          (status, headers.get("vary"), headers.get("content-encoding"), body),
                          (406, "accept-encoding", None, b""))
                status, headers, body = request_h2(port, path, GZIP)
                check(f"HTTP/2 {path} falls back to identity",
                      (status, headers.get("vary"), headers.get("content-encoding"), body),
                      (200, "accept-encoding", None, expected))
                return headers

            check_fallback("/stream", STREAM_BODY)
            file_headers = check_fallback("/file/page.html", page)
            check("HTTP/2 file length", file_headers.get("content-length"), str(len(page)))
            etag = file_headers["etag"]
            status, headers, body = request_h2(port, "/file/page.html", GZIP, "HEAD")
            check("HTTP/2 HEAD", (status, headers.get("content-length"), headers.get("content-encoding"), body),
                  (200, str(len(page)), None, b""))
            status, headers, body = request_h2(port, "/file/page.html", {**GZIP, "if-none-match": etag})
            check("HTTP/2 revalidation", (status, headers.get("vary"), headers.get("etag"), body),
                  (304, "accept-encoding", etag, b""))
            # Negotiate before evaluating validators or applying even a valid range.
            partial = {"range": "bytes=0-2"}
            for extra in ({"if-none-match": etag}, partial, {**partial, "if-none-match": etag},
                          {"range": "bytes=invalid"}, {"range": f"bytes={len(page)}-"}):
                refused = {"accept-encoding": "gzip, identity;q=0", **extra}
                status, headers, body = request_h2(port, "/file/page.html", refused)
                check(f"HTTP/2 refuses identity before processing {extra}",
                      (status, headers.get("vary"), headers.get("etag"), headers.get("content-range"), body),
                      (406, "accept-encoding", None, None, b""))
            status, headers, body = request_h2(port, "/file/page.html", {**GZIP, **partial})
            check("HTTP/2 range of the identity representation",
                  (status, headers.get("vary"), headers.get("content-encoding"), headers.get("content-range"), body),
                  (206, "accept-encoding", None, f"bytes 0-2/{len(page)}", page[:3]))
            status, headers, body = request_h2(port, "/large", GZIP)
            check("HTTP/2 finite gzip", (status, headers.get("content-encoding"), gzip.decompress(body)),
                  (200, "gzip", b"roxum compresses this line. " * 16))
    finally:
        check("HTTP/2 server exit", stop(server), 0)
    # Invalid trailers trigger resets after the Roc handler has completed.
    log.seek(0)
    check_contract_markers(log.read().decode(errors="replace"), client.sent)


def check_drained(server, port):
    """A compressed stream that ends on a drain ends its gzip stream, with
    the keep-alive bytes compressed in it."""
    connection = DrainConnection("127.0.0.1", port, timeout=10)
    try:
        response = connection.stream("/beats", GZIP)
        check("beats: head", response.getheader("content-encoding"), "gzip")
        decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
        text = b""
        while text.count(b"beat") < 2:
            part = response.read1(65536)
            if not part:
                raise RuntimeError("beats: response ended before the second keep-alive")
            text += decoder.decompress(part)
            if decoder.eof:
                raise RuntimeError("beats: gzip stream ended before the drain")
        os.killpg(server.pid, signal.SIGTERM)
        text += decoder.decompress(response.read())
    finally:
        connection.close()
    if not decoder.eof or not text.startswith(b"first\n") or b"never" in text:
        raise RuntimeError(f"beats: decompressed {text!r}, ended: {decoder.eof}")
    check("beats: bytes after gzip", decoder.unused_data, b"")
    check("beats: exit status", server.wait(timeout=10), 0)


def main(executable):
    directory = tempfile.mkdtemp()
    public = pathlib.Path(directory) / "public"
    public.mkdir()
    (public.parent / "config").mkdir()
    (public.parent / "config" / "local.toml").write_text("")
    (public / "page.html").write_bytes(b"<p>a page that compresses well</p>\n" * 2000)
    # Content-Encoding must exclude the selected file even above the size threshold.
    packed = gzip.compress(PACKED_BODY, mtime=0)
    if len(packed) <= 32:
        raise RuntimeError("packed.html.gz must exceed the default compression threshold")
    (public / "packed.html").write_bytes(PACKED_BODY)
    (public / "packed.html.gz").write_bytes(packed)
    # HEAD revalidates with Last-Modified, which represents whole seconds.
    os.utime(public / "page.html", (1_700_000_000, 1_700_000_000))
    (public / "photo.png").write_bytes(b"\x89PNG" + b"\x00" * 4000)
    (public / "tiny.txt").write_bytes(b"tiny")
    for size in (31, 32, 33):
        (public / f"{size}.txt").write_bytes(b"x" * size)
    log = tempfile.TemporaryFile()
    server = subprocess.Popen([executable], cwd=directory, stdout=subprocess.PIPE, stderr=log, text=True,
                              start_new_session=True)
    try:
        port = read_port(server)
        ready_workers(server)

        status, plain_headers, plain = request(port, "/json")
        check("/json without Accept-Encoding", (status, plain_headers.get("content-encoding"), plain_headers.get("vary")),
              (200, None, "accept-encoding"))
        paths = ("/json", "/large", "/svg", "/events-x", "/grpcatalog")
        for path in paths:
            status, headers, body = request(port, path, GZIP)
            check(f"{path} compressed", (status, headers.get("content-encoding"), headers.get("vary")), (200, "gzip", "accept-encoding"))
            original = request(port, path)[2]
            check(f"{path} decompresses", gzip.decompress(body), original)
            check(f"{path} Content-Length", int(headers["content-length"]), len(body))
            if len(body) * 2 > len(original):
                raise RuntimeError(f"{path}: {len(body)} compressed bytes")
        await_contract_markers(log, 1 + 2 * len(paths))
        status, headers, body = request(port, "/json", GZIP, "HEAD")
        _, get_headers, get_body = request(port, "/json", GZIP)
        check("HEAD", (status, headers.get("content-encoding"), headers.get("content-length"), body),
              (200, "gzip", str(len(get_body)), b""))

        status, headers, body = request(port, "/error", GZIP)
        check("an error reply", (status, headers.get("content-encoding")), (400, "gzip"))
        if b"roxum" not in gzip.decompress(body):
            raise RuntimeError("an error reply: the body differs")

        for path, label in (("/small", "a body of 32 bytes or less"), ("/image", "an image"),
                            ("/encoded", "an encoded body"), ("/narrow", "below the route's above_bytes"),
                            ("/grpc", "a gRPC response"), ("/plain", "a route without the layer")):
            status, headers, body = request(port, path, GZIP)
            expected_encoding = "br" if path == "/encoded" else None
            check(label, (status, headers.get("content-encoding")), (200, expected_encoding))
        check("no Vary without the layer", request(port, "/plain", GZIP)[1].get("vary"), None)
        status, headers, body = request(port, "/svg-extra", GZIP)
        check("only SVG images participate in negotiation",
              (status, headers.get("content-encoding"), headers.get("vary"), body), (200, None, None, plain))
        check("no Vary for an image", request(port, "/image", GZIP)[1].get("vary"), None)

        for accept in ("", "gzip;q=0", "br", "identity"):
            status, headers, body = request(port, "/json", {"Accept-Encoding": accept})
            check(f"Accept-Encoding: {accept}", (status, headers.get("content-encoding"), headers.get("vary"), body),
                  (200, None, "accept-encoding", plain))

        for first, second, encoding in (("*", "gzip;q=0", None), ("br", "gzip", "gzip")):
            status, headers, body = request(port, "/json", {"Accept-Encoding": first, "accept-encoding": second})
            check("gzip across field lines", (status, headers.get("content-encoding")), (200, encoding))
            check("negotiated response body", gzip.decompress(body) if encoding else body, plain)

        print("bodies in memory: PASS")
        check_trailer_negotiation(port)
        check_streams(port)
        print("bodies written as they go: PASS")
        check_files(port, public)
        print("files: PASS")
        check_drained(server, port)
        print("a stream that ends on a drain: PASS")
        check_http2(executable, public)
        print("HTTP/2 compression: PASS")
    finally:
        if server.poll() is None:
            server.kill()
            server.wait(timeout=6)
        log.close()
        shutil.rmtree(directory)


if __name__ == "__main__":
    main(sys.argv[1])
