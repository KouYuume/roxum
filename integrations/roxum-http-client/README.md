# roxum-http-client

An HTTP/1.1 client written in Roc over roxum's `Tcp`: the host keeps the connections, and the protocol (requests,
responses, redirects) is Roc. Waiting for a server suspends only the request; its thread serves other requests
meanwhile. Requests and responses are [roc-lang/http](https://github.com/roc-lang/http)'s `Request` and `Response`.

```roc
app [program] {
	pf: platform "../../platform/main.roc",
	hc: "../../integrations/roxum-http-client/package/main.roc",
	http: "https://github.com/roc-lang/http/releases/download/2.0.0/6ZUwqYhCS8PU9Mo6MF7oV82ET2o7KYb57CLKDq4cq4sS.tar.zst",
}

import hc.HttpClient
import http.Method
import http.Request

# In init!: one client, kept in the model.
client = HttpClient.client!(HttpClient.Config.{}).map_err(|_| StartupErr("cannot create HTTP client"))?

# In a handler:
request = Request.from_method(Method.GET).with_uri("https://tax.example.com/rates/JP")
response = HttpClient.send_with!(model.client, request, HttpClient.SendOptions.{
	secret_headers: [{ name: "Authorization", prefix: "Bearer ", secret: model.tax_token }],
})?
```

The app names roc-lang/http by the same URL as this package, so that both use the same `Request` and `Response`.

## Settings

`HttpClient.Config`: `timeout_milliseconds` (30 s, the whole exchange including redirects and the final response check; a request's
`with_timeout` takes precedence), `maximum_body_bytes` (8 MiB), `maximum_redirects` (10),
`retry_on_stale_connection` (on), and `ca` (`HttpClient.Ca.System`, or `HttpClient.Ca.File(path)` for a PEM file).
`client!` fails when the CA certificates cannot be loaded, so call it in `init!`.

## Behaviour

- One client sends to any URL. All clients and threads in a process share the connections.
  With `Auto`, a process with `N` threads can use `64 × N` connections per origin (scheme, host, port),
  including for origins first used in `init!`. A request gets `HttpClientBusy` if it waits for a free
  connection until its deadline. The defaults allow up to `100 × N` idle connections across all origins
  with a 90-second idle timeout. The host closes expired connections at the next pool check.
  Call `HttpClient.configure!` during `init!` before the first outbound request. After `init!` returns,
  calls return `HttpClientInvalidConfig` even when no connections have opened
- Host names that differ only in ASCII case share the same pool and connection limit.
  Each request keeps its URL's host spelling in the `Host` header. Different ports, schemes,
  and TLS trust settings use separate pools
- A 4xx or 5xx response is `Ok`; look at `response.status()`
- In request and redirect URLs, use brackets only for IPv6 addresses, for example `http://[::1]:8080/`.
  The client rejects malformed IPv6 literals and unbracketed IPv6 addresses with `HttpClientInvalidUrl`
- Ports in request and redirect URLs must use decimal digits and be in the range 1 to 65535.
  An omitted or empty port selects the scheme's default
- The client returns `HttpClientInvalidResponse` for status codes outside 100..599 or codes that do not consist
  of exactly three ASCII digits
- Redirects (301, 302, 303, 307, 308) are followed. Relative locations preserve the query, including colons and UTF-8 non-breaking spaces,
  and omit the fragment. 301, 302, and 303 turn a request other than GET or HEAD into a GET
  without a body. The client then removes `Content-Type`, `Content-Encoding`, and `Content-Language` from both regular
  and secret headers. 307 and 308 preserve the method and body. Moving to another origin drops the secret headers
  and `Authorization`, `Cookie`, `Proxy-Authorization`, and `WWW-Authenticate`. A redirect from https to http is refused
- The client checks all headers before connecting. Names must be tokens. Values may contain horizontal tabs
  but no other control characters (including CR, LF, and DEL). The client reserves `Host`, `Content-Length`,
  and `Transfer-Encoding`
- The host checks the secret bytes and writes the header, so the token never passes through Roc.
  An invalid secret value returns `HttpClientInvalidHeader(name)`. If `secret_headers` includes `Connection`,
  the client closes the connection after the response because the secret may contain `close`
- When an idle connection turns out closed by the server, the request is sent again on a new connection: any request
  of which nothing was sent, and GET, HEAD, OPTIONS, or TRACE when no response came back. Other methods return
  `HttpClientClosed`
- With `decompress` (on by default), `Accept-Encoding` defaults to `identity` for requests with `Range` and
  `gzip, zstd` otherwise. Regular or secret headers can override it. The client checks again after each redirect.
- Response field values lose only surrounding ASCII spaces and horizontal tabs. Other UTF-8 whitespace is preserved, including in content coding names.
- The client preserves the body and headers of 206 responses so byte offsets still match the selected representation.
  For other responses, the client decodes gzip and Zstandard in reverse order
  across all `Content-Encoding` lines. Each step must fit `maximum_body_bytes`. Decoding removes `Content-Encoding` and `Content-Length`. If any coding is unsupported,
  the original body and headers pass through unchanged
- When decoding, the client returns `HttpClientInvalidResponse` for a missing compressed frame.
  A complete frame can decode to an empty body.
  Responses to HEAD and empty 204, 205 and 304 responses keep their original headers without decoding
- When decoding concatenated gzip members, the client applies the limit to their combined output.
  A truncated member or a mismatch
  in the trailer CRC32 or size (ISIZE) returns `HttpClientInvalidResponse`

## Errors

`HttpClientInvalidUrl(Str)`, `HttpClientInvalidMethod`, `HttpClientInvalidHeader(Str)` (the header's name),
`TcpResolveFailed`, `TcpResolveTimedOut`, `TcpConnectFailed`, `TcpConnectTimedOut`, `TcpTlsFailed`, `HttpClientBusy`,
`HttpClientTimedOut`, `HttpClientClosed`, `HttpClientInvalidResponse(Str)`, `HttpClientBodyTooLarge`,
`HttpClientOverloaded` (the process's requests hold more memory than `Server.Limits.request_memory`),
`HttpClientTooManyRedirects`, and `HttpClientInsecureRedirect`.

## Testing

`zig build test-http-client` runs `tests/http-client` against local HTTP and HTTPS servers (ECDSA and RSA
certificates from a CA made for the run) in every backend and allocator mode. `tests/roc/run-http-client-tests.sh`
runs the unit tests of the URL and HTTP/1.1 modules.

## Not supported yet

- Streaming bodies; Brotli responses
- Proxies, HTTP/2, cookies, and client certificates
