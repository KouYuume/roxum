# Changelog

Changes to the roxum platform and its integrations, newest first. The platform and each integration have their own versions; see [versioning](docs/design/versioning.md). An entry about an integration starts with its name.

## Unreleased

### Breaking changes

- File redirects replace application Location fields. File ranges replace application Content-Range fields on 206 and 416.
- roxum-postgres returns `PostgresTooManyParameters` for more than 65,535 parameters per statement.
- `Handler.StreamEnd` adds `MultipartRejected`. Streaming wrappers must release their own resources and forward this reason unchanged to the wrapped `abort!`.
- TOML offset date-times reject second 60 outside the final UTC minute of a month.
- `Reply` adds the platform marker `ChunkAborted` for multipart chunk rejections. Forward or decorate rejected replies so cleanup runs once, including through streaming callback wrappers.
- roxum-postgres omits server message text from login and query errors and rejects statement timeouts above PostgreSQL’s limit of 2,147,483,647 ms.
- roxum-postgres rejects manual SAVEPOINT and RELEASE on a managed Tx. Use nested transaction callbacks to keep rollback scopes independent.
- Multipart.streaming matches Content-Type field names without regard to ASCII case for requests constructed in Roc.
- File replies cap Last-Modified at an earlier valid Date supplied by the application.
- roxum-postgres rejects transaction-ending statements on a managed Tx and checks the active isolation level before an explicit nested transaction. Both hex and escape bytea output are supported.
- HTTP/2 responses supply a missing Date. Files cap future Last-Modified values at the response time and accept obsolete HTTP dates for If-Modified-Since.

- roxum-grpc ignores only spaces and horizontal tabs around the request media type and the `te: trailers` token. A non-breaking space around the media type yields HTTP 415. Around `trailers`, it causes `GrpcWire.request_metadata` to return `Err(InvalidHeaders)`.
- TOML integer settings round directly to F32, which can change the result for large integers near a rounding midpoint.
- `roxum-postgres` rejects duplicate column names in returned rows, including NULLs. Use distinct aliases.
- `roxum-postgres` rolls back a nested callback that ignores a SQL error and returns Ok. After successful cleanup the inner call returns `PostgresTransactionRolledBack` and the outer transaction can continue.
- TOML configuration and `roxum-postgres` reject finite numbers that round to infinity in F32 fields.

- `roxum-postgres` returns `PostgresIsolationMismatch` for a nested `transaction_with!` requesting a different isolation level. Use `transaction!` to inherit the outer level.
- `roxum-postgres` rejects unknown columns even when their value is NULL in a returned row.
- Multipart readers reject whitespace around parameter equals signs and trim only spaces and horizontal tabs around media types. A trailing non-breaking space on the request media type yields 415.

- `Compression.decompress_requests`, `Compression.layer` and precompressed file selection now ignore only spaces and horizontal tabs around coding names. A non-breaking space next to `gzip` no longer selects gzip. The same whitespace rule applies to media types in `Compression.layer`.
- `roxum-http-client` preserves trailing non-breaking spaces in redirect queries when following `Location`.
- `roxum-http-client` preserves non-breaking spaces in response field values, including individual content coding names. Only surrounding spaces and horizontal tabs are removed.
- `RateCounter` keeps elapsed time consistent with the active window when concurrent updates arrive out of timestamp order.

- Static files ignore malformed byte ranges surrounded by Unicode whitespace and return the full file.
- `roxum-grpc` accepts HTTP `Content-Encoding` values such as `Identity` and `IDENTITY` as uncompressed.
- HTTP/2 access logs and request counters report `too_large` when the server resets a stream because a whole request body exceeds the server limit. Previously these resets counted as `client_closed`.
- Directory redirects preserve static segments and replace a captured trailing `%2F` or `%2f` with a single slash so the redirected URL reaches the index.
- `roxum-grpc` preserves protocol error codes in server and duplex streams even when the diagnostic exceeds the application's `status_bytes` limit.

- `roxum-http-client` returns `HttpClientTimedOut` when a response completes at or after the deadline, including responses that need no decoding.
- `protoc-gen-roc` rejects module names reserved by the pinned Roc compiler before writing files. Enum constants such as `VALUE` no longer conflict with codec parameters.
- `Path.url` requires a flat parameter record. A nested record now yields `InvalidValue` for a declared parameter or `UnknownParam` for an extra field, both naming the outer field. A nested field can no longer supply or override a route parameter.
- `Compression.layer` now negotiates compression for media types such as `application/grpcatalog` that share a prefix with gRPC. These responses can receive gzip or a 406. gRPC and gRPC-Web types, including their message format suffixes, remain excluded.
- `Path.new` rejects static segments that decode to `.` or `..` because URL resolution removes them.
- `MultipartBody.Parser.phase` includes `Closing`. Handle it in exhaustive matches while the parser waits for the end of the closing delimiter line.
- HTTP/1 access logs and diagnostics now report only the path for absolute-form targets. An omitted path appears as `/`.

- `Compression.layer` now matches `image/svg+xml` and `text/event-stream` exactly, ignoring case and parameters. It skips `image/svg+xml-extra` and negotiates `text/event-stream-x`, which can now receive gzip or a 406 response.
- For `MethodNotAllowed` and `BadPath`, the router now selects the fallback using the path after `before_routing`, just as for `NotFound`. A later `BeforeBody` rewrite updates the path the fallback sees without switching to another router's fallback.
- The platform-only helper `Compression.plan` now takes `Stream` or `File({ size, range_requested })` as its fourth argument in place of `Err(Unknown)` or `Ok(size)`. It returns a `Try` with the plan on success or `Err(NotAcceptable)`. Applications should use `Compression.layer`.
- HTTP/1 access logs and metrics now report `timeout` when a buffered or streamed response exceeds its write deadline. Requests previously counted as `client_closed` can move to `timeout` with the same status, including 200.
- HTTP/2 access logs and metrics now count zero body bytes for finite responses rejected before submission. The recorded status and `encode_failed` outcome stay the same.
- When routing fails, nested fallbacks with matching prefixes of equal depth now prefer a static segment over a parameter at the first position where they differ. For example, `/users/me` takes precedence over `/users/{id}` for `NotFound`, `MethodNotAllowed` and `BadPath` in either registration order. Longer matching prefixes still win.
- Access logs and metrics now distinguish the static route `/items/%7Bid%7D` from the parameterized route `/items/{id}`. Route matching is unchanged. Update dashboard filters for literal braces and check the [observability limits](docs/guides/observability.md). If the split brings the total above 512 distinct patterns, metrics use `route=""` for all requests. Logs and metrics truncate escaped route names at 256 bytes, which can merge counts for names with the same prefix.
- HTTP/2 access logs and metrics now report `timeout` when the server's response write deadline interrupts a reply. Completed replies keep their outcome when another stream times out. Requests previously counted as `client_closed` can move to `timeout` or `handled` with the same status.
- HTTP/1 access logs and metrics now keep the route and count completed body writes when a stream is interrupted. A graceful drain also counts the final gzip bytes. Per-route request and byte totals can increase.
- `Path.url` now percent-encodes characters such as `?`, `#`, and spaces in static route segments while preserving existing escapes. `Path.new` rejects malformed escapes and segments that cannot be encoded without changing which route matches. Write a literal percent sign as `%25` in a pattern.
- `Tcp.read!` with `maximum_bytes` set to zero now returns `Ok([])` without waiting or consuming a byte. Pass `1` to read one byte.
- roxum-http-client and `Tcp.with_origin!` now apply the full `Auto` limit of 64 connections per thread to pools opened during `init!`. A two-thread process can use 128 connections to each such origin. To cap every origin at 64 connections per process, set `HttpClient.Limits.maximum_requests_per_host` or `Tcp.OriginLimits.connections_per_origin` to `Server.Count.Fixed(64)` before the first outbound request. This also caps origins first used after startup.
- roxum-http-client now shares idle connections and the per-origin connection limit across ASCII case variations of a host name. The `Host` header keeps the spelling from each request URL. Update exact matches on the `origin` label in TCP pool metrics to use lowercase HTTP client host names.
- `Compression.layer` now weakens strong `ETag` values in headers and trailers when it applies gzip. Existing weak tags and tags on identity responses are unchanged.
- `Compression.layer` no longer applies dynamic gzip to 206 Partial Content responses. If an eligible 206 cannot use identity, the layer returns an empty 406 without `Content-Range`. Ranges of precompressed files keep their original encoding.
- The router now preserves a fallback's `Allow` header on 405 responses regardless of header name casing, without adding a second field.
- `Path.new` now rejects malformed route patterns, including a non-final catch-all, and patterns containing consecutive slashes. `Path.url` rejects values the router would refuse, including `a//b`, and accepts a single trailing slash in catch-all values.
- roxum-http-client now rejects `HttpClient.configure!` after `init!` returns, even before the first outbound request. The same applies to `Tcp.configure_origins!`. Set process-wide limits during `init!` before the host first tries to create an origin pool. Closing all connections does not reopen configuration.
- roxum-http-client now defaults to `Accept-Encoding: identity` for range requests and returns 206 responses without decoding. Set `Accept-Encoding` explicitly to request ranges of compressed files.
- HTTP/1 now skips the `Reply.stream` and `Reply.stream_with` callbacks for HEAD requests and 204, 205, and 304 responses, matching HTTP/2. Move required effects into the handler.
- The server now rejects startup if any `Server.Timeouts` field or `Server.Limits.queue_timeout_milliseconds` exceeds 18,446,744,073,709 milliseconds, the largest whole millisecond duration that fits in a 64-bit unsigned nanosecond count.
- The HTTP/2 request body timeout now starts when request metadata is complete. Time spent waiting for the connection lock or decoding headers no longer shortens the body timeout.
- `Compression.layer` skips negotiation for 205 Reset Content responses, so rejecting all content codings no longer changes a 205 to a 406. HTTP/1 now sends 205 file responses with zero content length even when the file is nonempty.
- A nested `OPTIONS *` route now receives no path parameters. Mounting it under a parameterized prefix no longer causes a router crash.
- HTTP/1.1 streams no longer send keep-alive bytes while waiting to write the terminal chunk. This also prevents uncompressed bytes from appearing after the gzip trailer.
- `Compression.layer` returns an empty 406 on either protocol when an eligible response cannot use gzip and the client rejects identity. HTTP/1 file requests with a `Range` field now negotiate identity before revalidation and range handling, and eligible 200, 206, 304 and 416 responses include `Vary: Accept-Encoding`.
- Multipart readers reject malformed request Content-Type parameters with 415. Malformed part parameters and unexpected bytes on the closing boundary line return 400 for both buffered and streaming uploads. Streaming uploads now call `abort!` when the parser detects an incomplete closing delimiter at the end of the body.
- When `field!` or `chunk!` rejects a streaming multipart upload, `abort!` now receives the last successful callback's state even when several callbacks ran on the same input chunk.
- `Compression.decompress!` returns `DecompressFailed` for zero-byte Zstandard input. `Compression.decompress_requests` returns 400 for such requests. A valid frame that decodes to an empty body still succeeds.
- File selection and `Compression.layer` now preserve existing `Vary` fields and skip adding `Accept-Encoding` when it is already listed. This prevents duplicate entries when a precompressed file is unavailable.
- roxum-http-client now returns `HttpClientInvalidResponse` when automatic decoding finds zero bytes instead of a gzip or Zstandard frame. Responses to HEAD, empty 204, 205 and 304 responses, and valid frames that decode to zero bytes still succeed.
- `Reply.file` and `Files.serve` now use only the selected file's validators for both the response and conditional requests. App-supplied `ETag` and `Last-Modified` values no longer produce duplicate headers.
- `Extract.Multipart` and `Multipart.streaming` now reject unterminated quoted parameters with 415 in the request's multipart `Content-Type` and 400 in a field's `Content-Disposition`. `Extract.require_multipart` performs the same `Content-Type` check before receiving the body.
- `Multipart.streaming` now accepts field headers up to and including `max_header_bytes` even when the final blank line spans chunks. If a header is exactly at the limit and the body ends partway through the terminating `\r\n\r\n`, both `Multipart.streaming` and `Extract.Multipart` now return 400 instead of 413.
- On HTTP/2, `Compression.layer` now sends streams and files eligible for dynamic gzip without compression. If the client excludes identity, the server returns 406 before evaluating file validators or ranges. HTTP/2 still supports gzip for in-memory bodies and precompressed files.
- `Reply.bytes` media type literals and `MediaType.from_str` now reject malformed parameters, including unquoted spaces and unterminated quotes. They also reject a trailing space or horizontal tab after the last parameter. Double-quoted values can contain semicolons and escaped quotes.
- `Files.serve` and `Reply.file` include subsecond modification and status change times in weak ETags. Use `If-None-Match` for revalidation. A whole-second `If-Modified-Since` can precede the file's fractional modification time. Requests with `If-Range` now ignore the range because file validators are weak.
- roxum-http-client now rejects malformed IPv6 addresses, unbracketed IPv6 addresses, and bracketed host names or IPv4 addresses in request and redirect URLs. Use `[::1]`, `localhost`, or `127.0.0.1` for loopback.
- roxum-http-client rejects signs, separators, and base prefixes in request and redirect URL ports with `HttpClientInvalidUrl`. Use decimal digits, for example `80` instead of `+80` or `0x50`.
- roxum-http-client now returns `HttpClientInvalidResponse` for malformed status codes such as `0200` and for codes above 599.
- roxum-http-client closes the connection after a request with a secret `Connection` header, even if its value does not include `close`. Use a regular header for non-secret connection options that allow reuse.
- roxum-http-client now follows relative redirects with colons in the query or fragment that previously returned `HttpClientInvalidUrl`.
- roxum-http-client skips the default `Accept-Encoding: gzip, zstd` when `secret_headers` supplies `Accept-Encoding`. A redirect to another origin drops secret headers and restores the default if decompression is enabled and no regular override remains.
- roxum-http-client drops `Content-Type`, `Content-Encoding`, and `Content-Language` supplied through `secret_headers` when a redirect changes the method to GET, matching regular headers.
- roxum-http-client decodes repeated and comma-separated `Content-Encoding` values in reverse order. Each step must fit `maximum_body_bytes`. If any coding is unsupported, the client preserves the entire encoded body and its headers.
- `Compression.decompress!` decodes all gzip members in order and applies `maximum_bytes` to their combined output. A truncated member or a mismatched trailer CRC32 or size (ISIZE) returns `DecompressFailed`. The `Compression.decompress_requests` layer responds with 400 for invalid data and 413 for oversized output.
- roxum-http-client applies `maximum_body_bytes` to the combined output of all gzip members. A truncated member or a mismatched trailer CRC32 or size returns `HttpClientInvalidResponse`.
- roxum-http-client checks secret header values before connecting and returns `HttpClientInvalidHeader(name)` for invalid bytes. Remove control characters other than horizontal tabs from header secrets.
- `Tcp.read!` returns `TcpFailed` if the socket ends without a TLS `close_notify` alert. Only a clean TLS shutdown returns `TcpClosed` on an established TLS connection.
- roxum-http-client returns `HttpClientClosed` for an HTTPS response delimited by connection closure without `close_notify`. Servers can send the alert or frame the response with `Content-Length` or chunked encoding.
- roxum-postgres reports `PostgresFailed` instead of `PostgresClosed` when a read on an established TLS connection encounters EOF without `close_notify`.
- `Reply.with_route`, `Reply.route` and the `Reply.Routed` tag are removed. The access log and metrics receive the pattern from the router. Code that inspects the result of dispatch can read `Router.dispatch_with_route!(router, initial, model, request).route`, which returns `Ok(pattern)` or `Err(Unrouted)`. Remove calls to `Reply.with_route`. A handler on a matched route gets its registered pattern automatically.
- When an `AfterHandler` stage in any layer around a route replaces the reply with a new one, rather than wrapping it, the access log's and metrics' `route` now still names the route. This also holds for a custom fallback's reply (`fallback`) and for the answer to a rejected path parameter (the route's pattern). The name was left out before.

### Added

- `Secret.is_http_field_value!` checks whether a host-held secret is valid in an HTTP field value without returning its bytes.

### Fixed

- roxum-cors preserves file replies, stream writers and inner compression layers when applying response headers. Missing files return 404 even with CORS enabled.

- HTTP/2 streaming responses can use all 64 regular fields and the full 16 KiB field section when no Content-Length is sent.

- `roxum-postgres` releases savepoints after rolling back failed callbacks and propagates cleanup errors.
- `Config.load!` and `Config.check_base` accept TOML numbers such as `1.2e-3` and report a complete diagnostic for signed non-decimal integers.
- Release validation counts literal Markdown following a block comment on the same line.

- `Router.dispatch_with_route!` preserves the `Try(Str, [Unrouted])` type of `route`, so callers can use `.is_ok()` and `.is_err()` without adding a type annotation.
- `roxum-grpc` greeting example accepts names up to the configured request limit without exceeding the response limit when adding the greeting.
- `RateCounter` starts with zeroed slot stamps in safe builds.

- `roxum-sse` example tick IDs wrap to zero after the largest U64, including on reconnect.
- `protoc-gen-roc` checks binding imports per service so unrelated services can use the same name in different scopes.
- `protoc-gen-roc` no longer reserves service binding names for schemas without services.
- `protoc-gen-roc` accepts messages named `GrpcMetadata` and `GrpcUnary` when generating only bidirectional RPC bindings.

- HTTP/2 access logs and metrics classify unsupported methods, invalid targets and invalid headers rejected during request conversion as `bad_request` with status 0. The stream still resets.
- `protoc-gen-roc` accepts `alias`, `is`, `not`, `then`, `type` and `when` as field and oneof names and their uppercase forms as enum constants.

- roxum-http-client retries eligible requests when a reused connection closes during header or body writes before any response arrives. A partially sent POST is never retried.

## 0.5.0

### Breaking changes

- Rebuild 0.4 applications with Roc `0.1.0-RC2` and the matching platform and host archives. See [migrating from 0.4](docs/guides/migrating-to-0.5.md).

### Added

- Send periodic writer keep-alives over HTTP/2, including the default SSE comment.
- End opted-in HTTP/2 response streams cleanly during graceful shutdown with `ends_on_drain`.
- Serve files over HTTP/2 with Content-Length, byte ranges and precompressed variants.
- Run application initialization once with `--check-init`. The [route response example](docs/guides/routing.md#testing-route-responses) uses it to test finite requests without opening a listener.

## 0.4.0

### Breaking changes

- `Server.Protocol` gains a `Tls(Server.Tls)` variant for TCP listeners. Update exhaustive protocol matches and rebuild with matching platform sources and host archives. See [migrating from 0.3](docs/guides/migrating-to-0.4.md).

### Added

- TCP listeners can serve HTTPS and native gRPC with TLS 1.2 or 1.3. ALPN selects HTTP/2 or HTTP/1.1. Each worker validates the certificate chain and private key at startup and limits pending handshakes. See [deployment](docs/guides/deployment.md#inbound-tls).

## 0.3.0

### Breaking changes

- Upgrade to Roc `0.1.0_RC1` (built from `15177e91f62cafddf5336c455e00e9f05427ac16`); Zig stays at 0.17.1. Roc 0.1 closes parser error types, fills a record's default fields only when its type is known where it is built, and evaluates expressions that do not depend on a function's arguments at compile time. Follow [migrating from 0.2](docs/guides/migrating-to-0.3.md) and rebuild applications with matching platform and integration bundles.
- Roc 0.1 links every Linux executable as a static PIE. The musl targets link `rcrt1.o`, which relocates the executable at startup, instead of `crt1.o`, with a position-independent `libc.a`; `zig build host` and the release bundles provide both.
- `HttpError` is a record with public `status` and `message` fields. Build one with `HttpError.{ status: 409, message: "..." }` and read its fields; `HttpError.make`, `HttpError.status`, and `HttpError.message` are removed.
- `Middleware.ChunkCheck.new` takes a record, `{ initial, step, finish }`.
- Parsers use one closed error type per format. `Extract.json` and `Extract.JsonBody` need `a.Json.Parseable([InvalidJson(Str)])`, and `Extract.typed_headers` and `Extract.Headers` need `a.Encoding.HttpHeader.Parseable([BadHeader, MissingHeader(Str)])`. The URL-encoded and multipart formats report a missing required field as `MissingRequiredField(name)` in their own error types.
- An app built with `--opt=interpreter` runs one thread per process: Roc's interpreter keeps a call on the thread that entered it. `Server.Threads.Fixed` above 1 stops its startup; raise `processes` to use more CPUs.
- roc-toml: `Toml.decode` and `Toml.decode_str` return the closed error types `[TomlDecode(Str), MissingRequiredField(Str)]` and `[TomlSyntax(Str), TomlDecode(Str), MissingRequiredField(Str)]`.
- roxum-postgres: rows decode with the closed error type `[PostgresDecodeFailed(Str), MissingRequiredField(Str)]`; a required column the row lacks is `MissingRequiredField(name)`.
- `Handler` gains a `Duplex` variant. Update exhaustive matches on handler variants.
- HTTP/2 streaming handlers receive body chunks before EOF. Streamed input now uses its own limit (unlimited by default) and can exceed `maximum_body_bytes`. The request-body deadline spans reception from the initial metadata, including callback time. A reset, timeout or disconnect can abandon a suspended handler. A response producer returning `Err(StreamClosed)` now aborts unfinished output. See [migrating from 0.2](docs/guides/migrating-to-0.3.md).
- roxum-grpc: 0.2.0 targets core `^0.3`. Rebuild with matching platform and integration bundles and regenerate service bindings when updating the Protobuf tools.

### Added

- `RequestExecution.decode_bytes!` runs a pure HTTP/2 request decoder with an owned input copy. Failure to allocate the heap or copy the input returns `RESOURCE_EXHAUSTED` for all four RPC forms. Unary, server-streaming and client-streaming decoders use `decode_bytes_with_response!` to send this status on allocation failure inside the codec. Bidirectional decoders use `decode_bytes_with_completion!` to finish an already started outbound message before sending the error trailers.

- A `Handler.typed` field that holds the reply of a field that failed can be typed `Try(_, Reply)`, so `?` sends that reply. `[Ok(_), Err(Reply)]` still works.
- HTTP/2 supports incremental request and response bodies, explicit response trailers, deadline trailers and independent input/output readiness through `Handler.duplex`.
- roxum-grpc: generated server-streaming, client-streaming and bidirectional services alongside Unary. The greeting example exercises all four forms with the distributed packages.
- roc-protobuf: matched 0.1.1 generator and wire library. Service generation supports all four RPC shapes. Codec-only generation remains platform-independent.

## 0.2.0

### Breaking changes

- Upgrade to Roc `9e85de7aba79eaeb8ca589ab6a1ea581274c8930` and Zig 0.17.1. `PathSegment.from_interpolation` and `QueryValue.from_interpolation` return assemblers accepting `Iter(Str)` instead of `List(Str)`; ordinary interpolation syntax is unchanged. Follow the [0.2 migration guide](docs/guides/migrating-to-0.2.md) and rebuild applications with matching platform and integration bundles.

- `Reply` includes `WithTrailers`; exhaustive matches must handle the new variant. `Http.Response` adds optional `trailers`, defaulting to an empty list. Nonempty trailers require a finite HTTP/2 response.

- roxum-proxy-headers: 0.2.0 uses the TCP/Unix peer representation in its public request types. Release bundles declare core `^0.2`; do not mix integrations from the 0.1 release with the 0.2 platform.

- `Http.Version` includes `Http20`; exhaustive matches must handle the new variant. Production HTTP/2 listeners are opt-in; HTTP/1 remains the default.

- Listener settings use `Server.Endpoint.Tcp({ address, port })` or `Server.Endpoint.Unix({ path })`; request peers use `RemoteAddr.Tcp({ ip, port })` or `RemoteAddr.Unix`. Match on the transport before using IP-based policies.

- Application and metrics listener addresses now use `IpAddr.V4` / `IpAddr.V6` instead of `Server.Ipv4Address`. Import `pf.IpAddr` and replace `Server.Ipv4Address.(a, b, c, d)` with `IpAddr.V4((a, b, c, d))`.

### Added

- roxum-grpc: finite, uncompressed typed Unary services with opt-in generated registration, bounded messages and metadata, status trailers, and pre-body deadlines. Cancellation and deadline expiry abandon suspended work; registered expiry responses deliver `DEADLINE_EXCEEDED`. Direct TCP/Unix and nginx TLS proxy acceptance use independent generated clients.

- roxum-grpc: runnable greeting service and release-artifact verification using the distributed generator and URL imports for the platform, gRPC integration and Protobuf library.

- roc-protobuf: standalone pure Roc bundle and matched protoc-gen-roc source distribution, with compiler compatibility metadata and bounded proto3 codecs including recursive messages.

- Opt-in cleartext HTTP/2 TCP/Unix listeners with finite response trailers, bounded connection/stream resources, worker scheduling, cancellation, execution deadlines and concurrent-stream shutdown. Inbound TLS remains a reverse-proxy responsibility.

- Filesystem Unix domain sockets for application and metrics listeners, with shared worker descriptors and identity-checked shutdown cleanup.
- roxum-proxy-headers: explicit `trust_unix` / `try_trust_unix` policies; ordinary CIDR trust rejects Unix forwarding headers.

- IPv6-only application and metrics listeners, preserving IPv6 peer addresses through request handling. IPv4 listener behavior is unchanged.

## 0.1.0

### Added

- The first release: a web server platform for Roc with typed handlers and extractors, routers checked at build time, middleware with typed tags and four stages, streaming, server-sent events, file serving, gzip, and outbound TCP and TLS. It runs on Apple silicon macOS and on arm64 and x86_64 Linux with musl.
- Integrations: `roxum-concurrency-limit`, `roxum-cookie`, `roxum-cors`, `roxum-http-client`, `roxum-normalize-path`, `roxum-postgres`, `roxum-proxy-headers`, `roxum-rate-limit`, `roxum-set-header`, `roxum-sse`, and `roxum-trace`.
