import Http

Server :: [].{

	## A TCP listener or a filesystem Unix socket. Unix paths must be absolute,
	## 1 to 103 UTF-8 bytes, without NUL, CR, or LF. The parent directory must
	## exist. Existing paths are never replaced; permissions follow the umask.
	Endpoint := [Tcp({ address : Http.IpAddr, port : U16 }), Unix({ path : Str })]

	## Connection time limits in milliseconds. The host refuses to start if
	## any value is outside 1 to 18,446,744,073,709 inclusive. Behind a load balancer, set
	## `keep_alive_idle_milliseconds` longer than the balancer's idle timeout
	## (60 s by default on AWS ALB) so the balancer never reuses a connection
	## roxum has just closed.
	Timeouts := {
		## Time to receive the first byte of the first request on a connection.
		initial_request_milliseconds : U64,

		## Time an idle keep-alive connection waits for the next request.
		keep_alive_idle_milliseconds : U64,

		## Time to receive a whole request head after its first byte.
		request_head_milliseconds : U64,

		## On HTTP/1, time for a whole buffered body or for each wait for streamed
		## input. On HTTP/2, time from metadata completion until the body arrives,
		## including time spent in callbacks.
		request_body_milliseconds : U64,

		## Time to write a whole response. HTTP/1 gives the head and each chunk
		## of a streamed response their own write timeout. On HTTP/2 the deadline
		## covers the whole response, even while data or keep-alives are sent.
		response_write_milliseconds : U64,
	}.{

		## 5 s for the first request and each request head, 15 s keep-alive idle,
		## and 30 s for each request body and response write.
		defaults : Server.Timeouts
		defaults = {
			initial_request_milliseconds: 5_000,
			keep_alive_idle_milliseconds: 15_000,
			request_head_milliseconds: 5_000,
			request_body_milliseconds: 30_000,
			response_write_milliseconds: 30_000,
		}
	}

	## How much memory the requests of one process may hold at once: their
	## live values, including those of requests waiting on a database or an
	## outside API. `Auto` takes the memory the server may use (on Linux, a
	## cgroup's `memory.max` when lower) divided among the processes, less
	## 192 MiB for each thread. Near the limit the process stops admitting new
	## requests as when it is overloaded; over it, reads from outside fail
	## with `TcpOverloaded`, which clients report as their own `...Overloaded`.
	MemoryLimit := [Auto, Bytes(U64)]

	## A limit on a request body read as a stream: `Bytes(count)`, or
	## `Unlimited`.
	BodyLimit := [Unlimited, Bytes(U64)]

	## Execution time from initial HTTP/2 headers, including body and queue waits.
	## Milliseconds takes 1 to 18_446_744_073_709; Unlimited adds no execution cap.
	ExecutionLimit := [Unlimited, Milliseconds(U64)]

	## A limit for one process. `Auto` is the value given for each limit
	## below times the process's threads; `Fixed(count)` is the process's
	## own.
	Count := [Auto, Fixed(U64)]

	## Resource and execution limits. Count limits and finite execution durations
	## must be at least 1; the host refuses to start otherwise.
	Limits := {
		## HTTP/2 only. Expiry resets the stream and cancels suspended effects;
		## arbitrary Roc computation is not forcibly interrupted. A finite response
		## admitted before expiry remains governed by the response write timeout.
		http2_execution : Server.ExecutionLimit ?? Server.ExecutionLimit.Unlimited,

		## Streamed responses the process writes at once (`Auto`: 64 for each
		## thread). A handler that returns a stream past this limit is answered
		## `503 Service Unavailable` instead, and its stream never runs. Each
		## live stream keeps its own heap until it ends.
		maximum_streams : Server.Count ?? Server.Count.Auto,

		## Requests waiting to run (`Auto`: 1,024 for each thread). At this
		## many the process stops accepting and leaves new connections to the
		## other processes. Under sustained overload, new cleartext HTTP/1
		## connections receive 503 and new HTTP/2 or TLS connections close.
		## A full queue or expired queue timeout rejects a waiting request
		## before its handler runs (HTTP/1 503 or HTTP/2 stream reset).
		maximum_queued_requests : Server.Count ?? Server.Count.Auto,

		## Queue wait in milliseconds, from 1 to 18,446,744,073,709 inclusive.
		queue_timeout_milliseconds : U64 ?? 5_000,

		## Requests the process has started and not finished, most of them
		## waiting for a database or an outside API (`Auto`: 1,024 for each
		## thread). The process rejects excess requests with HTTP/1 503
		## or an HTTP/2 stream reset and stops accepting as above.
		maximum_requests_in_progress : Server.Count ?? Server.Count.Auto,

		## Connections the process holds at once (`Auto`: 4,096 for each
		## thread; `Fixed` takes 1 to 65,536 for each thread). Past this many
		## the process stops accepting until one closes.
		maximum_connections : Server.Count ?? Server.Count.Auto,

		request_memory : Server.MemoryLimit ?? Server.MemoryLimit.Auto,

		## Buffered body limit. On HTTP/1, BodyLimit.whole replaces this
		## default and exceeding the effective limit returns 413. On HTTP/2,
		## exceeding this cap resets the stream. A lower route limit returns
		## 413 while the body still fits the server cap.
		maximum_body_bytes : U64 ?? 2_097_152,

		## A request body read incrementally by `Handler.streaming` or
		## `Handler.duplex`. `Unlimited` by default: the request's
		## memory limit still holds.
		##
		## Use `BodyLimit.streamed` to override this limit for a route.
		maximum_streamed_body_bytes : Server.BodyLimit ?? Server.BodyLimit.Unlimited,
	}.{

		## Default count, memory, body, and execution limits.
		defaults : Server.Limits
		defaults = {}
	}

	## How many threads one process runs requests on. `Auto` uses one per CPU
	## the process may use, counting a Linux cgroup's CPU limit (`cpu.max`),
	## up to 256. `Fixed(count)` takes 1 to 256.
	##
	## An app whose code puts a function in a `Box` links a part of Roc's
	## runtime that is not yet safe on several threads. It runs on one thread:
	## `Auto` then uses one and says so on stderr, and `Fixed` above 1 stops
	## startup. Raise `processes` instead.
	Threads := [Auto, Fixed(U16)]

	## Where a request's ID (`Http.Request.request_id`) comes from. The host
	## decides it when the request head arrives, so logs name the request
	## even when the host answers it without running the app. `Generate`
	## makes a new random 128-bit ID, 32 lowercase hex digits, for every
	## request. `TrustIncoming` keeps the ID in the request's `x-request-id`
	## field when there is exactly one and it is 1 to 128 visible ASCII
	## bytes, and generates one otherwise; use it only when every request
	## arrives through a proxy that sets or replaces `x-request-id`.
	RequestIdSource := [Generate, TrustIncoming]

	## Whether each process writes an access log: one JSON line on stderr per
	## response, including the ones the host answers without running the app
	## (`503` when overloaded, `400`, `408`, a crash's `500`). `Off` is the
	## default. A line names the time, method, route pattern, status, outcome,
	## body bytes, durations, process pid, and request ID; `JsonLinesWithPath`
	## adds the request path without its query. Bodies, headers, cookies, and
	## the client's address are never written.
	##
	## A process hands lines to a thread of its own, so a slow stderr never
	## holds a request; when stderr falls far behind, lines are dropped and
	## counted.
	AccessLog := [Off, JsonLines, JsonLinesWithPath]

	## Whether the server answers on an admin port of its own, apart from
	## the app's: `/metrics` in the Prometheus text format, `/ready`, and
	## `/live`. `Off` is the default. Give the admin port its own address,
	## such as `127.0.0.1` when an agent on the same machine reads it, or
	## `0.0.0.0` when Prometheus reads it across the network: the metrics name
	## the app's routes and its load.
	##
	## The supervisor answers it, so it answers even while every process is
	## busy. `/live` answers 200 while the supervisor runs. `/ready` answers
	## 200 while at least one process is up and the server is not draining,
	## and 503 otherwise. Neither checks the app's own dependencies; write a
	## route for that.
	Metrics := [Off, Listen(Server.Endpoint)]

	## Inbound TLS on a TCP listener. Workers read the certificate chain
	## (leaf first) and matching private key from these paths at startup.
	Tls := {
		certificate_chain_path : Str,
		private_key_path : Str,

		## Absolute time from admission, in milliseconds (1 to 3,600,000).
		handshake_timeout_milliseconds : U64 ?? 5_000,

		## Concurrent handshakes per worker (1 to 65,536). Each uses a connection slot.
		maximum_pending_handshakes : U32 ?? 64,
	}

	## Http1 serves cleartext HTTP/1.1. Http2 uses cleartext prior knowledge.
	## Tls prefers HTTP/2 when ALPN offers h2 and serves HTTP/1.1
	## when the client offers http/1.1 alone or omits ALPN.
	Protocol := [Http1, Http2, Tls(Server.Tls)]

	## Where the server listens, its connection timeouts, its limits, and how
	## many threads and processes serve it. Returned by the app's `init!`;
	## `threads`, `processes`, `drain_timeout_milliseconds`, `request_id`,
	## `access_log`, `metrics`, and `protocol` may be left out. The processes
	## (1 to 64, 1 by default) share nothing: each runs `init!` and has its own model,
	## pools, and limits. One process with a thread per CPU shares them all;
	## more processes keep a host failure in one from stopping the others.
	ListenOptions := {
		## V6 listeners accept IPv6 only; groups are host-order U16 values.
		## Scoped addresses requiring an interface identifier are not supported.
		endpoint : Server.Endpoint,
		protocol : Server.Protocol ?? Server.Protocol.Http1,
		timeouts : Server.Timeouts,
		limits : Server.Limits,
		threads : Server.Threads ?? Server.Threads.Auto,
		processes : U16 ?? 1,

		## On SIGTERM or SIGINT the server stops accepting, closes idle
		## keep-alive connections, and lets requests and streams in progress
		## finish, each response closing its connection; it exits 0 once they
		## have. Past this many milliseconds (1 to 3,600,000; 20 s by default)
		## it cuts what is left and exits 1. A second signal does the same at
		## once.
		drain_timeout_milliseconds : U64 ?? 20_000,
		request_id : Server.RequestIdSource ?? Server.RequestIdSource.Generate,
		access_log : Server.AccessLog ?? Server.AccessLog.Off,
		metrics : Server.Metrics ?? Server.Metrics.Off,
	}
}
