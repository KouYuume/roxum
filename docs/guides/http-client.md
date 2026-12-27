# Calling HTTP APIs

roxum calls outside HTTP and HTTPS APIs through the
[`roxum-http-client`](../../integrations/roxum-http-client/README.md) package. The protocol is Roc; the host keeps the
connections and waits for the server. While one request waits for an answer, its thread serves other requests.

The code on this page follows the [layered-service test fixture](../../tests/layered-app/fixture/README.md), whose
`api/TaxRateApi.roc` asks a tax-rate service for the rate on every quote; `zig build test-layered-app` runs it against
a stand-in service, and `zig build test-http-client` checks the client itself.

## Adding the package

Requests and responses are [roc-lang/http](https://github.com/roc-lang/http)'s `Request` and `Response`. Name that
package by the same URL as `roxum-http-client` does, so both use the same types:

```roc
app [program] {
	pf: platform "../../platform/main.roc",
	hc: "../../integrations/roxum-http-client/package/main.roc",
	http: "https://github.com/roc-lang/http/releases/download/2.0.0/6ZUwqYhCS8PU9Mo6MF7oV82ET2o7KYb57CLKDq4cq4sS.tar.zst",
}

import hc.HttpClient
import http.Method
import http.Request
import pf.Server
```

## A client in `init!`

Make one client in `init!` and keep it in the model. One client sends to any URL, and all the process's clients share
the connections.

```roc
client = HttpClient.client!(HttpClient.Config.{}).map_err(|_| StartupErr("cannot load the CA certificates"))?
```

`HttpClient.Config` takes:

| field | default | |
|---|---|---|
| `timeout_milliseconds` | 30 s | the whole exchange, redirects included; a request's `with_timeout` takes precedence |
| `maximum_body_bytes` | 8 MiB | a larger response is `HttpClientBodyTooLarge`, as it came and decompressed |
| `maximum_redirects` | 10 | |
| `retry_on_stale_connection` | on | see [Connections](#connections) |
| `ca` | `HttpClient.Ca.System` | `HttpClient.Ca.File(path)` trusts the CA certificates in a PEM file instead, such as a company CA |
| `decompress` | on | see [Compressed responses](#compressed-responses) |

`client!` loads the CA certificates and fails when there are none, so a container image without them stops at
startup rather than at the first call. On Debian and Alpine images, install `ca-certificates`.

## Sending a request

Enclose IPv6 addresses in brackets, as in `http://[::1]:8080/`. The client accepts compressed IPv6
and embedded IPv4 addresses such as `[::ffff:192.0.2.1]`. Use host names and IPv4 addresses without
brackets. Invalid literals and unbracketed IPv6 addresses return `HttpClientInvalidUrl` before connection.

Use decimal digits for ports in request URLs and redirect targets. The client accepts ports from 1 to 65535.
An omitted or empty port selects the scheme's default. A port such as `+80`, `8_0`, or `0x50` returns
`HttpClientInvalidUrl` before the client connects to that target.

```roc
request = Request.from_method(Method.GET)
	.with_uri("https://tax.example.com/rates/JP")
	.add_header("Accept", "application/json")
	.with_timeout(TimeoutMilliseconds(2_000))

response = HttpClient.send!(model.client, request)?
if response.status() == 200 {
	rate : Try({ rate_percent : U64 }, _)
	rate = Encoding.Json.parse(Str.from_utf8_lossy(response.body()))
	...
}
```

- A 4xx or 5xx response is `Ok`. Look at `response.status()`: a 404 from the API may mean "no such item" rather than
  a failure
- Status codes must be exactly three ASCII digits in the range 100 to 599. For example, the client accepts
  `599` and returns `HttpClientInvalidResponse` for `600` or `0200`. This lets callers distinguish an invalid
  upstream response from a valid 5xx response. [RFC 9110 §15](https://www.rfc-editor.org/rfc/rfc9110.html#section-15)
  recommends treating invalid codes as server errors. A gateway can map this error to 502 Bad Gateway.
- Header names must be tokens. Values may contain horizontal tabs but no other control characters
  (including CR, LF, and DEL). The client reserves `Host`, `Content-Length`, and `Transfer-Encoding`
  and rejects requests that set them
- The client skips automatic decoding for 206 responses. See [Compressed responses](#compressed-responses).

For HTTPS responses whose body ends at connection closure, the client requires
a TLS `close_notify` alert. A premature disconnect returns `HttpClientClosed`.
A response is already complete once the client receives the declared
`Content-Length` or the end of a chunked body including its trailers.

## Compressed responses

With `decompress` on (the default), the client sets `Accept-Encoding` to `identity` for requests
with `Range` and to `gzip, zstd` otherwise. An explicit `Accept-Encoding` takes precedence.
The client checks regular and secret headers on each redirect after dropping secrets on a change of origin.

For example, `Range: bytes=0-1` requests the first two uncompressed bytes by default.
If you also set `Accept-Encoding: gzip`, the range can refer to the compressed bytes instead.
The client returns a 206 response without decoding, even when the range covers the entire file.
This keeps the body consistent with `Content-Range`, `Content-Encoding`, and `Content-Length`.

For other responses, including a 200 when the server ignores the range, the client reads all
`Content-Encoding` lines as one ordered list. For example,
`Content-Encoding: zstd, gzip` means the client removes gzip first and then Zstandard.
Only spaces and horizontal tabs are trimmed around each coding name.
After decoding it removes `Content-Encoding` and `Content-Length`. If any coding is unsupported, such as
`br`, the client returns the original body and headers without decoding any layer.

`maximum_body_bytes` applies to the received body and to the output of each decoding step. Exceeding it
returns `HttpClientBodyTooLarge`. The client checks compressed frames only when decoding a response.
Each decoding step requires a valid frame. Missing or invalid frames return `HttpClientInvalidResponse`,
but a complete frame can decode to an empty body. Responses to HEAD
and empty 204, 205 and 304 responses keep their original headers without decoding.
The host decompresses off the request threads. The client checks the deadline before each step and again
before returning any successful response, including one that needs no decoding. A step already in progress can finish after the deadline. With
`decompress: Bool.False`, nothing is added or decompressed.

When decoding concatenated gzip members, the client joins their decompressed bytes in order.
The size limit applies to the combined result. If any member is truncated or its trailer CRC32 or size (ISIZE) is wrong,
the client returns `HttpClientInvalidResponse` without a partial body.

## Tokens and API keys

An API key or token travels as a secret header: the host writes it into the request, and Roc code holds only a
handle. Read it in `init!` from a file of its own, like a database password:

```roc
tax_token = Secret.from_file!(settings.tax.token_file).map_err(|_| StartupErr("cannot read the tax token file"))?
```

and give it to the request that needs it:

```roc
HttpClient.send_with!(model.client, request, HttpClient.SendOptions.{
	secret_headers: [{ name: "Authorization", prefix: "Bearer ", secret: model.tax_token }],
})
```

The client checks every header before connecting. For a secret header, it checks the name and prefix in Roc
and the secret bytes in the host. An invalid value returns `HttpClientInvalidHeader(name)` without sending
any part of the request or including the value in the error.

The secret goes only with that request. Put the call in an adapter (`TaxRateApi` in the example), so the rest of the
app neither sees the token nor repeats the options. For `Authorization: Basic`, store the already encoded
`user:password` in the file.

## Redirects

301, 302, 303, 307, and 308 are followed, up to `maximum_redirects`:

- Relative locations resolve against the current URL. From `/events/today`, a `Location` of
  `next?at=12:30#part:1` requests `/events/next?at=12:30`. The client omits the fragment.
- The client trims only spaces and horizontal tabs around the `Location` field value. If the query
  ends in a UTF-8 non-breaking space (U+00A0), the redirected request keeps both bytes (`C2 A0`).
- 301, 302, and 303 turn a request other than GET or HEAD into a GET without a body; 307 and 308 repeat it
- When switching to GET, the client removes `Content-Type`, `Content-Encoding`, and `Content-Language` from both regular and secret headers
- Moving to another origin (scheme, host, or port) drops the secret headers and `Authorization`, `Cookie`,
  `Proxy-Authorization`, and `WWW-Authenticate`
- A redirect from https to http is `HttpClientInsecureRedirect`: the request would travel in plain text

## Connections

- Host names are compared without regard to ASCII case. For example, `http://EXAMPLE.com`
  and `http://example.com:80` share idle connections and the same limit. Each request keeps
  the host spelling from its URL in the `Host` header. Different hosts, ports, schemes, or TLS
  trust settings use separate pools.
- With `Auto`, a process with `N` threads can use up to `64 × N` connections at once per origin and keep
  up to `100 × N` idle across all origins.
  A request that finds all slots in use waits for one and gets `HttpClientBusy` if none comes back before its deadline.
- During `init!`, `Auto` counts one thread. For example, if `init!` makes a request and returns a two-thread
  configuration, the same pool can then serve 128 concurrent requests and reuse the connection opened in `init!`.
- A regular `Connection` header containing `close` prevents reuse after the response. A `Connection` header
  sent through `secret_headers` always prevents reuse because the client cannot inspect its value.
  Other secret headers, such as `Authorization`, do not affect reuse.
- All clients and threads in a process share these limits. Call `HttpClient.configure!` during `init!` before
  the first outbound request. `Fixed` sets a process-wide count. In this example each origin gets up to
  512 connections and all origins together can keep up to 800 idle connections.

  ```roc
  HttpClient.configure!(HttpClient.Limits.{
      maximum_requests_per_host: Server.Count.Fixed(512),
      maximum_idle_connections: Server.Count.Fixed(800),
  }).map_err(|_| StartupErr("invalid HTTP client limits"))?
  ```

  The third limit, `idle_timeout_milliseconds`, defaults to 90 seconds. The host closes expired connections
  before expanding pools at startup and when acquiring or returning a connection. An expired connection
  can stay open until the next check.

  With `N` threads, startup fails if a fixed count exceeds `1,024 × N` connections per origin or
  `65,536 × N` idle connections overall.

  The limits become final when `init!` returns or the host first tries to create an origin pool, whichever comes first.
  Later calls return `HttpClientInvalidConfig`, even if no outbound connection has opened or all have closed.

When the server closes an idle connection just as it is reused, the request may fail without an answer. The client
then sends it again on a new connection, but only when that cannot repeat it on the server: any request of which
nothing was sent, and GET, HEAD, OPTIONS, or TRACE when no response came back. This includes a disconnect between writing the headers and the final blank line. A POST, PUT, PATCH, or DELETE gets
`HttpClientClosed` instead. Set `retry_on_stale_connection: Bool.False` for an API whose GETs change something.

## Errors

| error | meaning | typical handling |
|---|---|---|
| `HttpClientTimedOut` | the deadline passed | 503 or 504 |
| `HttpClientBusy` | the origin pool stayed full until the deadline, or the worker could not register a lease | 503 |
| `HttpClientClosed` | the server closed the connection before the response ended | 502 |
| `HttpClientInvalidResponse(Str)` | invalid HTTP/1.x response or invalid compressed body | 502 |
| `HttpClientBodyTooLarge` | the body is over `maximum_body_bytes` | 502 |
| `HttpClientOverloaded` | the process's requests hold more memory than `Server.Limits.request_memory`, so the response was not read | 503 |
| `HttpClientTooManyRedirects`, `HttpClientInsecureRedirect` | as named | 502 |
| `TcpResolveFailed`, `TcpResolveTimedOut` | the host name did not resolve | 502 |
| `TcpConnectFailed`, `TcpConnectTimedOut` | no address accepted a connection | 502 |
| `TcpTlsFailed` | the certificate is not trusted, or does not name the host | 502 |
| `HttpClientInvalidUrl(Str)`, `HttpClientInvalidMethod`, `HttpClientInvalidHeader(Str)` | the request itself is wrong | a bug in the app |

In an adapter, map these to what the core understands (`Unavailable` in the example) and log which call failed.
Messages carry the header's name, never its value.

## A call that fails half-way

A handler that calls an API and also changes the database can fail between the two: the payment API charged the
card, then the database write failed; or the order was committed, then the confirmation call timed out and the client
retries. A database transaction cannot undo the outside call. Choose what fits the operation:

- **Idempotency keys**: send a key per operation (`Idempotency-Key` for APIs that support it, such as payment
  APIs), so a repeated call counts once
- **Outbox**: write "call this API" into the same transaction as the change, and let a separate job make the call after
  the commit
- **Compensation**: undo the outside effect when a later step fails, such as refunding a charge

Do not call outside APIs inside `Postgres.transaction!`: the transaction keeps its connection and locks while it
waits ([Databases](database.md#transactions)).

## Not supported yet

- Reading a body as a stream
- Brotli responses, proxies, HTTP/2, cookies, and client certificates


Response framing is bounded separately from the decoded body. A response head
and each chunk-size or trailer line may occupy at most 64 KiB. The retained wire
buffer is limited to eight times `maximum_body_bytes` plus 64 KiB, including
chunk framing and trailers. The wire budget is checked first; exceeding it returns
`HttpClientBodyTooLarge`. Within that budget, oversized heads or chunk lines return
`HttpClientInvalidResponse`. These limits also apply to fragmented input.
