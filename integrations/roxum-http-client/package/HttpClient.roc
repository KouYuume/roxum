import HttpUrl
import HttpWire
import http.Request
import http.Response
import pf.Compression
import pf.Instant
import pf.Secret
import pf.Server
import pf.Tcp

## An HTTP/1.1 client over roxum's `Tcp` (D7): the protocol is Roc, the
## host keeps the connections. Requests and responses are
## [roc-lang/http](https://github.com/roc-lang/http)'s `Request` and
## `Response` (D15). Make a client in `init!` and keep it in the model.
##
## ```roc
## # In init!:
## client = HttpClient.client!(HttpClient.Config.{}).map_err(|_| StartupErr("cannot create HTTP client"))?
##
## # In a handler:
## request = Request.from_method(Method.GET).with_uri("https://tax.example.com/rates/JP")
## response = HttpClient.send_with!(model.client, request, HttpClient.SendOptions.{
##     secret_headers: [{ name: "Authorization", prefix: "Bearer ", secret: model.tax_token }],
## })?
## ```
##
## - One client sends to any URL. The worker's clients share the connections.
##   By default, each thread adds 64 slots per origin and 100 idle slots
##   across all origins. The default idle timeout is 90 seconds.
## - A 4xx or 5xx response is `Ok`; look at its status
## - A malformed status code or one outside 100..599 returns `HttpClientInvalidResponse`
## - Redirects are followed up to `maximum_redirects`. Switching to GET
##   drops Content-Type, Content-Encoding, and Content-Language from
##   both regular and secret headers. Moving to another
##   origin drops the secret headers and `Authorization`, `Cookie`,
##   `Proxy-Authorization`, and `WWW-Authenticate`. A redirect from https to
##   http is `HttpClientInsecureRedirect`
## - When an idle connection turns out closed, the request is sent again on
##   a new connection: any request that left nothing, and GET, HEAD,
##   OPTIONS, or TRACE when no response came back
## - With `decompress` (on by default), `Accept-Encoding` defaults to `identity`
##   for requests with `Range` and `gzip, zstd` otherwise. Regular or secret
##   headers can override it. The client preserves 206 bodies and headers
##   so byte offsets stay valid. For other responses, the client decodes gzip
##   and Zstandard in reverse application order and removes
##   `Content-Encoding` and `Content-Length` after decoding. Each step
##   must fit `maximum_body_bytes`. If any coding is unsupported, the
##   client keeps the original body and headers. A missing compressed
##   frame returns `HttpClientInvalidResponse`, even for the first layer.
##   HEAD and empty 204, 205 and 304 responses keep their headers
HttpClient := [].{

	## The CA certificates trusted for https: the system's, or those in a PEM
	## file at an absolute path.
	Ca := [System, File(Str)]

	Config := {
		## The whole exchange, redirects included. A request's own timeout
		## (`Request.with_timeout`) takes precedence.
		timeout_milliseconds : U64 ?? 30_000,
		maximum_body_bytes : U64 ?? 8_388_608,
		maximum_redirects : U64 ?? 10,
		retry_on_stale_connection : Bool ?? Bool.True,
		ca : HttpClient.Ca ?? HttpClient.Ca.System,
		decompress : Bool ?? Bool.True,
	}

	## A header whose value the host writes: `prefix`, then the secret
	## (D14). The host checks the secret before connecting. Its bytes never pass through Roc.
	## A secret `Connection` field prevents reuse after this request, regardless of its value.
	SecretHeader : { name : Str, prefix : Str, secret : Secret }

	SendOptions := {
		secret_headers : List(HttpClient.SecretHeader) ?? [],
	}

	Client :: {
		timeout : U64,
		maximum_body_bytes : U64,
		maximum_redirects : U64,
		retry : Bool,
		tls : Tcp.Tls,
		decompress : Bool,
	}

	## The process's connection limits, shared by all its clients: requests
	## in flight at once per origin (`Auto`: 64 for each thread; `Fixed`
	## sets a process total from 1 to 1024 × thread count), idle connections
	## across origins (`Auto`: 100 per thread, `Fixed` sets a process total
	## from 0 to 65536 × thread count), and how long one may stay idle. Host names that differ
	## only in ASCII case share the same pool for the same port and TLS settings.
	Limits := {
		maximum_requests_per_host : Server.Count ?? Server.Count.Auto,
		maximum_idle_connections : Server.Count ?? Server.Count.Auto,
		idle_timeout_milliseconds : U64 ?? 90_000,
	}

	## Changes the process's connection limits. Call it during `init!` before
	## the first outbound request. It returns `HttpClientInvalidConfig` for
	## a late call, a fixed request limit of zero, or an invalid idle timeout.
	## Startup fails if a fixed count exceeds the limit for the final
	## number of threads.
	configure! : HttpClient.Limits => Try({}, [HttpClientInvalidConfig])
	configure! = |HttpClient.Limits.({ maximum_requests_per_host, maximum_idle_connections, idle_timeout_milliseconds })|
		Tcp.configure_origins!(
			Tcp.OriginLimits.{
				connections_per_origin: maximum_requests_per_host,
				idle_connections: maximum_idle_connections,
				idle_timeout_milliseconds,
			},
		).map_err(|TcpInvalidOriginLimits| HttpClientInvalidConfig)

	## Makes a client. It fails when the CA certificates for https cannot be
	## loaded, so call it in `init!`.
	client! : HttpClient.Config => Try(HttpClient.Client, [HttpClientCaUnavailable, HttpClientInvalidConfig])
	client! = |config| {
		if config.timeout_milliseconds == 0 or config.maximum_body_bytes == 0 {
			return Err(HttpClientInvalidConfig)
		}
		tls = match config.ca {
			System => Tcp.Tls.On
			File(path) => Tcp.Tls.OnWithCaFile(path)
		}
		match Tcp.check_ca!(tls) {
			Ok({}) => {}
			Err(TcpCaUnavailable) => return Err(HttpClientCaUnavailable)
		}
		Ok(
			HttpClient.Client.(
				{
					timeout: config.timeout_milliseconds,
					maximum_body_bytes: config.maximum_body_bytes,
					maximum_redirects: config.maximum_redirects,
					retry: config.retry_on_stale_connection,
					tls,
					decompress: config.decompress,
				},
			),
		)
	}

	## Sends `request` and returns the final response, after redirects.
	send! = |client, request| HttpClient.send_with!(client, request, HttpClient.SendOptions.{})

	## `send!` with options for this request, such as secret headers.
	send_with! = |HttpClient.Client.(client), request, HttpClient.SendOptions.({ secret_headers })| {
		started = Instant.now!({})
		timeout = match request.timeout() {
			TimeoutMilliseconds(milliseconds) => milliseconds
			NoTimeout => client.timeout
		}
		method = request.method_str()
		HttpWire.check_method(method)?
		headers = request.headers().map(|header| (header.name, header.value))
		for (name, value) in headers {
			HttpWire.check_header(name, value)?
		}
		for secret_header in secret_headers {
			HttpWire.check_header(secret_header.name, secret_header.prefix)?
			if !Secret.is_http_field_value!(secret_header.secret) {
				return Err(HttpClientInvalidHeader(secret_header.name))
			}
		}
		url = HttpUrl.parse(request.uri()).map_err(|InvalidUrl(problem)| HttpClientInvalidUrl(problem))?
		var $hop = { url, method, headers, body: request.body(), secrets: secret_headers }
		var $redirects = 0
		while Bool.True {
			hop = $hop
			message = exchange!(client, with_accept_encoding(hop, client.decompress), started, timeout)?
			location = HttpWire.header(message.headers, "location")
			redirect = [301, 302, 303, 307, 308].contains(message.status)
			match (redirect, location) {
				(Bool.True, Ok(target)) => {
					if $redirects >= client.maximum_redirects {
						return Err(HttpClientTooManyRedirects)
					}
					$hop = next_hop(hop, message.status, target)?
					$redirects = $redirects + 1
				}
				_ => {
					response = response_of(decoded!(client, hop.method, message, started, timeout)?)
					return finish_response(response, started, timeout, Instant.now!({}))
				}
			}
		}
	}
}

Hop : {
	url : HttpUrl.Parts,
	method : Str,
	headers : List((Str, Str)),
	body : List(U8),
	secrets : List(HttpClient.SecretHeader),
}

has_header : Hop, Str -> Bool
has_header = |hop, name|
	HttpWire.header(hop.headers, name).is_ok() or hop.secrets.any(|header| header.name.caseless_ascii_equals(name))

## Compute the default for this exchange only. A redirect can drop a secret
## Range or Accept-Encoding header when the origin changes.
with_accept_encoding : Hop, Bool -> Hop
with_accept_encoding = |hop, decompress| {
	if !decompress or has_header(hop, "accept-encoding") {
		return hop
	}
	encoding = if has_header(hop, "range") {
		"identity"
	} else {
		"gzip, zstd"
	}
	{ ..hop, headers: hop.headers.append(("accept-encoding", encoding)) }
}

body_header : Str -> Bool
body_header = |name| ["content-type", "content-encoding", "content-language"].any(|field| name.caseless_ascii_equals(field))

## The request a redirect asks for (RFC 9110 §15.4): 301, 302, and 303 turn
## a request other than GET or HEAD into a GET without a body, as browsers,
## Go, and reqwest do; 307 and 308 repeat it.
next_hop : Hop, U16, Str -> Try(Hop, [HttpClientInvalidUrl(Str), HttpClientInsecureRedirect])
next_hop = |hop, status, location| {
	url = HttpUrl.resolve(hop.url, location).map_err(|InvalidUrl(problem)| HttpClientInvalidUrl(problem))?
	if hop.url.scheme == Https and url.scheme == Http {
		return Err(HttpClientInsecureRedirect)
	}
	to_get = status <= 303 and hop.method != "GET" and hop.method != "HEAD"
	(method, body, kept, secrets) = if to_get {
		("GET", [], hop.headers.drop_if(|(name, _)| body_header(name)), hop.secrets.drop_if(|header| body_header(header.name)))
	} else {
		(hop.method, hop.body, hop.headers, hop.secrets)
	}
	if HttpUrl.same_origin(hop.url, url) {
		Ok({ ..hop, url: url, method: method, body: body, headers: kept, secrets })
	} else {
		sensitive = ["authorization", "cookie", "proxy-authorization", "www-authenticate"]
		Ok({ url, method, body, headers: kept.drop_if(|(name, _)| sensitive.any(|dropped| name.caseless_ascii_equals(dropped))), secrets: [] })
	}
}

## Repeated field lines form one list in application order. Check the
## entire list before decoding so an unknown coding keeps the body intact.
content_codings : List((Str, Str)) -> List(Compression.Coding)
content_codings = |headers| {
	var $codings = []
	for (name, value) in headers {
		if name.caseless_ascii_equals("content-encoding") {
			for item in value.split_on(",") {
				named = HttpWire.trim_ows(item)
				if named.caseless_ascii_equals("gzip") or named.caseless_ascii_equals("x-gzip") {
					$codings = $codings.append(Compression.Coding.Gzip)
				} else if named.caseless_ascii_equals("zstd") {
					$codings = $codings.append(Compression.Coding.Zstd)
				} else if named != "" {
					return []
				}
			}
		}
	}
	$codings
}

## Both starting another layer and returning the final body require time
## left on the original request's deadline.
decode_step : List(Compression.Coding), Instant, U64, Instant -> Try([Decode(Compression.Coding), Done], [HttpClientTimedOut])
decode_step = |pending, started, timeout, now| {
	_ = remaining_milliseconds(started, timeout, now)?
	match pending.last() {
		Ok(coding) => Ok(Decode(coding))
		Err(_) => Ok(Done)
	}
}

decoded! = |client, method, message, started, timeout| {
	# A 206 may contain only part of a frame. Even a complete frame must
	# stay encoded so the body matches the offsets in Content-Range.
	if !client.decompress or message.status == 206 {
		return Ok(message)
	}
	# A bodyless response can describe an encoding without carrying a frame.
	if message.body.is_empty() and (method == "HEAD" or [204, 205, 304].contains(message.status)) {
		return Ok(message)
	}
	codings = content_codings(message.headers)
	if codings.is_empty() {
		return Ok(message)
	}
	framing = ["content-encoding", "content-length"]
	headers = message.headers.drop_if(|(name, _)| framing.any(|dropped| name.caseless_ascii_equals(dropped)))
	var $body = message.body
	var $pending = codings
	while Bool.True {
		coding = match decode_step($pending, started, timeout, Instant.now!({}))? {
			Done => return Ok({ ..message, body: $body, headers })
			Decode(next) => next
		}
		# A decoded body may be empty, but every remaining coding needs a frame.
		if $body.is_empty() {
			return Err(HttpClientInvalidResponse("missing compressed data for the next content coding"))
		}
		$body = match Compression.decompress!($body, coding, client.maximum_body_bytes) {
			Ok(body) => body
			Err(DecompressedTooLarge) => return Err(HttpClientBodyTooLarge)
			Err(DecompressFailed) => return Err(HttpClientInvalidResponse("the body does not decompress as its content-encoding says"))
		}
		$pending = $pending.drop_last(1)
	}
}

# A final read can cross the deadline even when no decoding is needed.
finish_response : Response, Instant, U64, Instant -> Try(Response, [HttpClientTimedOut])
finish_response = |response, started, timeout, now| {
	_ = remaining_milliseconds(started, timeout, now)?
	Ok(response)
}

expect {
	started = Instant.from_nanoseconds(5_000_000)
	finish = |ns| finish_response(Response.from_status(200), started, 1, Instant.from_nanoseconds(ns))
	match (finish(5_999_999), finish(6_000_000), finish(6_000_001)) {
		(Ok(response), Err(HttpClientTimedOut), Err(HttpClientTimedOut)) => response.status() == 200
		_ => Bool.False
	}
}

response_of : HttpWire.Message -> Response
response_of = |message|
	Response.from_status(message.status)
		.with_headers(message.headers.map(|(name, value)| { name, value }))
		.with_body(message.body)

## One request on one connection, sent again on a new connection when an
## idle one turns out closed (see `HttpClient`).
exchange! = |client, hop, started, timeout|
	match attempt!(client, hop, started, timeout, Bool.True) {
		Err(Stale) if client.retry => without_stale(attempt!(client, hop, started, timeout, Bool.False))
		other => without_stale(other)
	}

without_stale = |result|
	match result {
		Ok(message) => Ok(message)
		Err(Stale) => Err(HttpClientClosed)
		Err(TcpBusy) => Err(HttpClientBusy)
		Err(TcpResolveFailed) => Err(TcpResolveFailed)
		Err(TcpResolveTimedOut) => Err(TcpResolveTimedOut)
		Err(TcpConnectFailed) => Err(TcpConnectFailed)
		Err(TcpConnectTimedOut) => Err(TcpConnectTimedOut)
		Err(TcpTlsFailed) => Err(TcpTlsFailed)
		Err(HttpClientTimedOut) => Err(HttpClientTimedOut)
		Err(HttpClientClosed) => Err(HttpClientClosed)
		Err(HttpClientInvalidHeader(name)) => Err(HttpClientInvalidHeader(name))
		Err(HttpClientInvalidResponse(problem)) => Err(HttpClientInvalidResponse(problem))
		Err(HttpClientBodyTooLarge) => Err(HttpClientBodyTooLarge)
		Err(HttpClientOverloaded) => Err(HttpClientOverloaded)
	}

## A secret Connection field may contain close. Only the host sees its value.
request_closes_connection : Hop -> Bool
request_closes_connection = |hop|
	HttpWire.asks_to_close(hop.headers) or hop.secrets.any(|header| header.name.caseless_ascii_equals("connection"))

# TcpUnsent applies to a single write. After the first header write,
# an earlier part of the request has already left the client.
closed_attempt = |reused, method, nothing_sent, received_any|
	if reused and !received_any and (nothing_sent or ["GET", "HEAD", "OPTIONS", "TRACE"].contains(method)) {
		Stale
	} else {
		HttpClientClosed
	}

expect List.all(["GET", "HEAD", "OPTIONS", "TRACE"], |method|
	closed_attempt(Bool.True, method, Bool.False, Bool.False) == Stale)
expect closed_attempt(Bool.True, "POST", Bool.True, Bool.False) == Stale
expect closed_attempt(Bool.True, "POST", Bool.False, Bool.False) == HttpClientClosed
expect closed_attempt(Bool.False, "GET", Bool.False, Bool.False) == HttpClientClosed
expect closed_attempt(Bool.True, "GET", Bool.False, Bool.True) == HttpClientClosed

attempt! = |client, hop, started, timeout, reuse_idle| {
	tls = match hop.url.scheme {
		Http => Tcp.Tls.Off
		Https => client.tls
	}
	# Match HttpUrl.same_origin while retaining the URL's authority for Host.
	origin = Tcp.Origin.{ host: hop.url.host.with_ascii_lowercased(), port: hop.url.port, tls, reuse_idle }
	Tcp.with_origin!(
		origin,
		remaining_milliseconds!(started, timeout)?,
		|connection| {
			reused = !Tcp.is_new!(connection)
			closed = closed_attempt(reused, hop.method, Bool.False, Bool.False)
			head = HttpWire.request_head({ method: hop.method, target: hop.url.target, authority: hop.url.authority, headers: hop.headers, body_length: hop.body.len() })
			match Tcp.write!(connection, head, remaining_on_connection!(connection, started, timeout)?) {
				Ok({}) => {}
				Err(TcpUnsent) => return Err(closed_attempt(reused, hop.method, Bool.True, Bool.False))
				Err(TcpTimedOut) => return Err(HttpClientTimedOut)
				Err(TcpReleased) => return Err(HttpClientClosed)
				Err(_) => return Err(closed)
			}
			for secret_header in hop.secrets {
				line = [Concat(Bytes("${secret_header.name}: ${secret_header.prefix}".to_utf8()), Concat(SecretValue, Bytes("\r\n".to_utf8())))]
				match Tcp.write_derived!(connection, secret_header.secret, line, remaining_on_connection!(connection, started, timeout)?) {
					Ok({}) => {}
					Err(TcpSecretRefused) => {
						Tcp.discard!(connection)
						return Err(HttpClientInvalidHeader(secret_header.name))
					}
					Err(TcpTimedOut) => return Err(HttpClientTimedOut)
					Err(TcpReleased) => return Err(HttpClientClosed)
					Err(_) => return Err(closed)
				}
			}
			match Tcp.write!(connection, "\r\n".to_utf8().concat(hop.body), remaining_on_connection!(connection, started, timeout)?) {
				Ok({}) => {}
				Err(TcpTimedOut) => return Err(HttpClientTimedOut)
				Err(TcpReleased) => return Err(HttpClientClosed)
				Err(_) => return Err(closed)
			}
			var $reader = HttpWire.reader(hop.method == "HEAD", client.maximum_body_bytes)
			var $received_any = Bool.False
			while Bool.True {
				outcome = match Tcp.read!(connection, 65_536, remaining_on_connection!(connection, started, timeout)?) {
					Ok(bytes) => {
						$received_any = Bool.True
						HttpWire.advance($reader, bytes, Bool.False)
					}
					Err(TcpClosed) => HttpWire.advance($reader, [], Bool.True)
					Err(TcpTimedOut) => return Err(HttpClientTimedOut)
					Err(TcpOverloaded) => return Err(HttpClientOverloaded)
					Err(_) => return Err(closed_attempt(reused, hop.method, Bool.False, $received_any))
				}
				match outcome {
					Done(message) => {
						if !message.reusable or request_closes_connection(hop) {
							Tcp.discard!(connection)
						}
						return Ok(message)
					}
					NeedMore(next) => {
						$reader = next
					}
					EndedEarly => return Err(closed_attempt(reused, hop.method, Bool.False, $received_any))
					TooLarge => {
						Tcp.discard!(connection)
						return Err(HttpClientBodyTooLarge)
					}
					Invalid(problem) => {
						Tcp.discard!(connection)
						return Err(HttpClientInvalidResponse(problem))
					}
				}
			}
		},
	)
}

## The I/O budget rounds up to whole milliseconds. At expiry return
## `HttpClientTimedOut`.
remaining_milliseconds! : Instant, U64 => Try(U64, [HttpClientTimedOut])
remaining_milliseconds! = |started, timeout| remaining_milliseconds(started, timeout, Instant.now!({}))

remaining_milliseconds : Instant, U64, Instant -> Try(U64, [HttpClientTimedOut])
remaining_milliseconds = |started, timeout, now| {
	elapsed = Instant.nanoseconds_between(started, now) // 1_000_000
	if elapsed >= timeout {
		Err(HttpClientTimedOut)
	} else {
		Ok(timeout - elapsed)
	}
}

remaining_on_connection! = |connection, started, timeout|
	match remaining_milliseconds!(started, timeout) {
		Ok(left) => Ok(left)
		Err(problem) => {
			Tcp.discard!(connection)
			Err(problem)
		}
	}

# The outer gzip layer has finished, but the inner Zstandard layer is still pending.
expect {
	started = Instant.from_nanoseconds(5_000_000)
	step = |ns| decode_step([Compression.Coding.Zstd], started, 1, Instant.from_nanoseconds(ns))
	match (step(5_999_999), step(6_000_000), step(6_000_001)) {
		(Ok(Decode(Compression.Coding.Zstd)), Err(HttpClientTimedOut), Err(HttpClientTimedOut)) => Bool.True
		_ => Bool.False
	}
}

# The final layer has finished. A late result must not be returned as a success.
expect {
	started = Instant.from_nanoseconds(5_000_000)
	step = |ns| decode_step([], started, 1, Instant.from_nanoseconds(ns))
	match (step(5_999_999), step(6_000_000), step(6_000_001)) {
		(Ok(Done), Err(HttpClientTimedOut), Err(HttpClientTimedOut)) => Bool.True
		_ => Bool.False
	}
}
