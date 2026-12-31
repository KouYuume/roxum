app [program] {
	pf: platform "../../platform/main.roc",
	sse: "../../integrations/roxum-sse/package/main.roc",
}

import sse.Sse

import "config/base.toml" as base_text : Str
import pf.Config
import pf.Concurrency
import pf.Tcp
import pf.Sleep
import pf.RequestExecution
import pf.Respond
import pf.BodyLimit
import pf.Middleware
import pf.Handler
import pf.MethodRouter
import pf.Reply
import pf.RequestBody
import pf.Response
import pf.ResponseHeader
import pf.HeaderValue
import pf.HeaderName
import pf.ResponseWriter
import pf.ResponseBody
import pf.Router
import pf.Server
import pf.IpAddr
import pf.Version

Model := { number : U64, limiter : Concurrency }

program = { init!, routes: Router.build(routes, {}) }

init! : {} => Try({ model : Model, listen : Server.ListenOptions }, [StartupErr(Str)])
init! = |{}| {
	if RequestExecution.decode_bytes!([], |bytes| bytes) != Err(Unavailable) or RequestExecution.elapsed_nanoseconds!({}) != Err(Unavailable) or RequestExecution.limit_nanoseconds!(0) != Err(Unavailable) or RequestExecution.limit_with_response!(0, Respond.to_response(Reply.text("unavailable"))) != Err(Unavailable) or RequestExecution.limit_with_trailers!(0, []) != Err(Unavailable) {
		return Err(StartupErr("execution controls must be unavailable in init"))
	}
	settings : { path : Str, metrics_path : Try(Str, [Missing]), execution_milliseconds : Try(U64, [Missing]), http1 : Try(Bool, [Missing]), body_bytes : Try(U64, [Missing]), body_milliseconds : Try(U64, [Missing]), write_milliseconds : Try(U64, [Missing]), maximum_streams : Try(U64, [Missing]), drain_milliseconds : Try(U64, [Missing]) }
	settings = Config.load!(base_text).map_err(|ConfigErr(message)| StartupErr(message))?
	limiter = match Concurrency.new!({ max_keys: 32 }) {
		Ok(value) => value
		Err(_) => return Err(StartupErr("limiter initialization failed"))
	}
	execution = match settings.execution_milliseconds {
		Ok(milliseconds) => Server.ExecutionLimit.Milliseconds(milliseconds)
		Err(Missing) => Server.ExecutionLimit.Unlimited
	}
	io_timeout = if settings.execution_milliseconds.is_ok() {
		10_000
	} else {
		1_000
	}
	Ok({
		model: Model.({ number: 42, limiter }),
		listen: {
			endpoint: if Str.is_empty(settings.path) {
				Server.Endpoint.Tcp({ address: IpAddr.V4((127, 0, 0, 1)), port: 0 })
			} else {
				Server.Endpoint.Unix({ path: settings.path })
			},
			protocol: if settings.http1 ?? Bool.False {
				Server.Protocol.Http1
			} else {
				Server.Protocol.Http2
			},
			threads: Server.Threads.Fixed(2),
			drain_timeout_milliseconds: settings.drain_milliseconds ?? 20_000,
			timeouts: { ..Server.Timeouts.defaults, request_head_milliseconds: 1_000, request_body_milliseconds: settings.body_milliseconds ?? io_timeout, response_write_milliseconds: settings.write_milliseconds ?? io_timeout },
			limits: {
				maximum_streams: match settings.maximum_streams {
					Ok(value) => Server.Count.Fixed(value)
					Err(Missing) => Server.Count.Auto
				},
				maximum_body_bytes: settings.body_bytes ?? 1024,
				maximum_streamed_body_bytes: Server.BodyLimit.Bytes(5),
				http2_execution: execution,
			},
			access_log: Server.AccessLog.JsonLines,
			metrics: match settings.metrics_path {
				Ok(metrics_path) => Server.Metrics.Listen(Server.Endpoint.Unix({ path: metrics_path }))
				Err(Missing) => Server.Metrics.Off
			},
			request_id: Server.RequestIdSource.TrustIncoming,
		},
	})
}

stream_fields : U64, U64 -> MethodRouter(Model, [], {})
stream_fields = |count, length| {
	value = HeaderValue.from_str(Str.from_utf8_lossy(List.repeat(97, length))) ?? crash "invalid test header"
	fields = List.repeat(ResponseHeader.{ name: HeaderName.("x"), value }, count)
	MethodRouter.get(Handler.static(|{}| Reply.stream(|writer| ResponseWriter.write!(writer, "ok".to_utf8())).with_headers(fields)))
}

routes : Router(Model, [], {})
routes = {
	handler = Handler.effectful(wait_and_answer!)
	methods = MethodRouter.methods([MethodRouter.get(handler), MethodRouter.post(handler)])
	Router.new.route("/stream-finish-http1", methods).route("/stream-finish", methods).route("/stream-finish-empty", methods).route("/stream-terminal-expiry", methods).route("/stream-terminal-pending", methods).route("/stream-terminal-wins", methods).route("/stream-no-content", methods).route("/stream-reset-content", methods).route("/stream-not-modified", methods).route("/stream-drain", methods).route("/stream-keep-alive", methods).route("/stream-output", methods).route("/stream-empty", methods).route("/stream-large", methods).route("/stream-expiry", methods).route("/stream-crash", methods).route("/stream-cancel", methods).route("/trailers", methods).route("/empty-trailers", methods).route("/invalid-trailers", methods).route("/echo", methods).route("/reject", methods).route("/invalid-response", methods).route("/sleep", methods).route("/cancel", methods).route("/permit", methods).route("/tcp", methods).route("/tcp-cancel", methods).route("/id", methods).route("/debug", methods).route("/debug-many", methods).route("/crash", methods).route("/decode-crash", methods).route("/decode-input", methods).route("/execution-elapsed", methods).route("/execution-zero", methods).route("/execution-stale", methods).route("/execution-limit", methods).route("/execution-cap", methods).route("/execution-unavailable", methods).route("/expiry-zero", methods).route("/expiry-invalid", methods).route("/expiry-replace", methods).route("/expiry-normal", methods)
		.route("/stream-count-63", stream_fields(63, 1))
		.route("/stream-count-64", stream_fields(64, 1))
		.route("/stream-count-65", stream_fields(65, 1))
		.route("/stream-bytes-16337", stream_fields(1, 16262))
		.route("/stream-bytes-16338", stream_fields(1, 16263))
		.route("/stream-bytes-16383", stream_fields(1, 16308))
		.route("/stream-bytes-16384", stream_fields(1, 16309))
		.route("/stream-bytes-16385", stream_fields(1, 16310))
		.route("/metadata-reject", MethodRouter.post(handler).layer([Middleware.Stage.BeforeBody(|_model, _head| Err(Reply.status(403)))]))
		.route("/metadata-reject-body", MethodRouter.post(handler).layer([Middleware.Stage.BeforeBody(|_model, _head| Err(Reply.text("denied").with_status(403)))]))
		.route("/metadata-reject-trailers", MethodRouter.post(handler).layer([Middleware.Stage.BeforeBody(|_model, _head| Err(Reply.text("denied").with_status(403).with_trailers([ResponseHeader.{ name: HeaderName.("x-result"), value: "done" }])))]))
		.route("/duplex-limit", MethodRouter.post(duplex).layer(BodyLimit.streamed(Server.BodyLimit.Bytes(4))))
		.route(
			"/duplex-reject",
			MethodRouter.post(duplex).layer([
				Middleware.Stage.OnChunk(
					Middleware.ChunkCheck.new({
						initial: {},
						step: |_state, _bytes| Err(Reply.status(403)),
						finish: |_state| Ok({}),
					}),
				),
			]),
		)
		.route(
			"/duplex-reject-end",
			MethodRouter.post(duplex).layer([
				Middleware.Stage.OnChunk(
					Middleware.ChunkCheck.new({
						initial: {},
						step: |state, bytes| Ok({ state, bytes }),
						finish: |_state| Err(Reply.status(403)),
					}),
				),
			]),
		)
		.route(
			"/duplex",
			MethodRouter.post(duplex).layer(BodyLimit.streamed(Server.BodyLimit.Unlimited)).layer([
				Middleware.Stage.OnChunk(uppercase),
				Middleware.Stage.AfterHandler(|_model, _head, reply| reply.with_headers([ResponseHeader.{ name: HeaderName.("x-duplex"), value: "checked" }])),
			]),
		)
		.route("/half-close", MethodRouter.post(handler).layer([Middleware.Stage.BeforeBody(half_close!)]))
		.route("/metadata-limit", MethodRouter.post(handler).layer(BodyLimit.whole(4)))
		.route("/input-limited", MethodRouter.post(incremental_input).layer(BodyLimit.streamed(Server.BodyLimit.Bytes(4))))
		.route("/input-count", MethodRouter.post(incremental_input).layer(BodyLimit.streamed(Server.BodyLimit.Unlimited)))
		.route("/input-wait", MethodRouter.post(incremental_input).layer(BodyLimit.streamed(Server.BodyLimit.Unlimited)))
		.route("/metadata-stream", MethodRouter.post(collect).layer(BodyLimit.streamed(Server.BodyLimit.Bytes(4))))
		.route("/metadata-stream-default", MethodRouter.post(collect))
		.route("/metadata-stream-chunks", MethodRouter.post(collect).layer(BodyLimit.streamed(Server.BodyLimit.Unlimited)))
		.route("/metadata-chunks", MethodRouter.post(handler).layer([Middleware.Stage.OnChunk(uppercase)]))
		.route("/metadata-wait", MethodRouter.post(handler).layer([Middleware.Stage.BeforeBody(metadata_wait!)]))
		.route("/metadata-deadline", MethodRouter.post(Handler.effectful(must_not_run!)).layer([Middleware.Stage.BeforeBody(metadata_wait!)]))
		.route("/metadata-zero", MethodRouter.post(Handler.effectful(must_not_run!)).layer([Middleware.Stage.BeforeBody(metadata_wait!)]))
}

half_close! = |Model.(state), head| {
	Concurrency.acquire!(state.limiter, head.request_id, 1).map_err(|_| Reply.status(429))?
	mode = Str.from_utf8_lossy(head.query)
	if mode == "expiry" {
		RequestExecution.limit_with_trailers!(500_000_000, [ResponseHeader.{ name: HeaderName.("x-result"), value: "expired" }]).map_err(|_| Reply.status(500))?
	}
	Err(
		Reply.stream(
			|writer| {
				if mode != "empty" {
					ResponseWriter.write!(writer, "first".to_utf8())?
				}
				if mode == "expiry" {
					Sleep.millis!(60_000)
					crash "half-close expiry resumed"
				}
				if mode != "empty" {
					ResponseWriter.write!(writer, List.repeat(120, 32_768))?
				}
				if mode == "implicit" {
					Ok({})
				} else {
					ResponseWriter.finish!(writer, [ResponseHeader.{ name: HeaderName.("x-result"), value: "done" }]).map_err(|_| StreamClosed)?
					Sleep.millis!(60_000)
					crash "half-close completion resumed"
				}
			},
		),
	)
}

metadata_wait! = |Model.(state), head| {
	if head.path == "/metadata-zero" {
		RequestExecution.limit_nanoseconds!(0).map_err(|_| Reply.status(500))?
		crash "expired metadata returned to middleware"
	}
	if head.path == "/metadata-deadline" {
		RequestExecution.limit_nanoseconds!(500_000_000).map_err(|_| Reply.status(500))?
	}
	Concurrency.acquire!(state.limiter, "cancel-key", 1).map_err(|_| Reply.status(429))?
	port = U16.from_str(Str.from_utf8_lossy(head.query)).map_err(|_| Reply.status(400))?
	Tcp.with_origin!(
		Tcp.Origin.{ host: "127.0.0.1", port, tls: Tcp.Tls.Off, reuse_idle: Bool.False },
		1_000,
		|connection| {
			Tcp.write!(connection, "ready".to_utf8(), 1_000)?
			Tcp.discard!(connection)
			Ok({})
		},
	).map_err(|_| Reply.status(500))?
	Ok(head)
}

must_not_run! = |_model, _context| {
	Sleep.millis!(1)
	crash "metadata deadline reached the body handler"
}

uppercase = Middleware.ChunkCheck.new({
	initial: {},
	step: |state, bytes| Ok({
		state,
		bytes: List.map(
			bytes,
			|byte| if byte == 'a' {
				'A'
			} else {
				byte
			},
		),
	}),
	finish: |_state| Ok({}),
})

collect : Handler(Model, [], {})
collect = Handler.streaming(
	Handler.Streaming.{
		begin!: |_model, _head| Ok([]),
		chunk!: |received, bytes| Ok(List.concat(received, bytes)),
		done!: |_model, received| Ok(Reply.text(Str.from_utf8_lossy(received))),
		abort!: |_received, _reason| {},
	},
)

incremental_input : Handler(Model, [], {})
incremental_input = Handler.streaming(
	Handler.Streaming.{
		begin!: |_model, head| {
			port = U16.from_str(Str.from_utf8_lossy(head.query)).map_err(|_| Reply.status(400))?
			Ok({ total: 0.U64, port, wait: head.path == "/input-wait" })
		},
		chunk!: |state, bytes| {
			if state.total == 0 {
				Tcp.with_origin!(
					Tcp.Origin.{ host: "127.0.0.1", port: state.port, tls: Tcp.Tls.Off, reuse_idle: Bool.False },
					1_000,
					|connection| {
						Tcp.write!(connection, "chunk".to_utf8(), 1_000)?
						Tcp.discard!(connection)
						Ok({})
					},
				).map_err(|_| Reply.status(500))?
				if state.wait {
					Sleep.millis!(60_000)
					crash "cancelled incremental input resumed"
				}
			}
			Ok({ ..state, total: state.total + List.len(bytes) })
		},
		done!: |_model, state| Ok(Reply.text(state.total.to_str())),
	},
)

wait_and_answer! = |Model.(state), context| {
	path = context.request.path
	if path == "/stream-finish-http1" {
		return Ok(
			Reply.stream(
				|writer| {
					if ResponseWriter.finish!(writer, []) != Err(Unavailable) {
						crash "HTTP/1 finish must be unavailable"
					}
					ResponseWriter.write!(writer, Str.to_utf8("unavailable"))
				},
			),
		)
	}
	if path == "/stream-finish" or path == "/stream-finish-empty" {
		return Ok(
			Reply.stream(
				|writer| {
					if RequestExecution.limit_with_trailers!(0, []) != Err(InvalidState) {
						crash "expiry trailers registered after headers"
					}
					if path == "/stream-finish" {
						ResponseWriter.write!(writer, Str.to_utf8("first"))?
					}
					if ResponseWriter.finish!(writer, [ResponseHeader.{ name: HeaderName.("Content-Length"), value: "0" }]) != Err(InvalidTrailers) {
						crash "invalid terminal fields accepted"
					}
					ResponseWriter.finish!(writer, [ResponseHeader.{ name: HeaderName.("X-Result"), value: "complete" }]).map_err(|_| StreamClosed)?
					if ResponseWriter.finish!(writer, []) != Err(InvalidState) {
						crash "repeated finish accepted"
					}
					if ResponseWriter.write!(writer, Str.to_utf8("late")) != Err(StreamClosed) {
						crash "write after finish accepted"
					}
					Ok({})
				},
			),
		)
	}
	if path == "/stream-terminal-expiry" or path == "/stream-terminal-pending" or path == "/stream-terminal-wins" {
		if path == "/stream-terminal-wins" {
			Concurrency.acquire!(state.limiter, "cancel-key", 1).map_err(|_| Reply.status(429))?
		}
		RequestExecution.limit_with_trailers!(300_000_000, [ResponseHeader.{ name: HeaderName.("X-Result"), value: "expired" }]).map_err(|_| Reply.status(500))?
		if RequestExecution.limit_with_trailers!(0, [ResponseHeader.{ name: HeaderName.("content-length"), value: "0" }]) != Err(InvalidTrailers) {
			crash "invalid expiry registration changed deadline"
		}
		return Ok(
			Reply.stream_with(
				ResponseWriter.Options.{ ends_on_drain: path == "/stream-terminal-wins" },
				|writer| {
					ResponseWriter.write!(writer, Str.to_utf8("first"))?
					if path != "/stream-terminal-expiry" {
						ResponseWriter.write!(writer, Str.to_utf8("end"))?
					}
					if path == "/stream-terminal-wins" {
						match ResponseWriter.finish!(writer, [ResponseHeader.{ name: HeaderName.("x-result"), value: "normal" }]) {
							Ok({}) => Ok({})
							Err(_) => crash "cancelled finish returned to application code"
						}
					} else {
						Sleep.millis!(60_000)
						crash "expiry trailers resumed application code"
					}
				},
			),
		)
	}
	if path == "/stream-no-content" or path == "/stream-reset-content" or path == "/stream-not-modified" {
		status = if path == "/stream-no-content" {
			204
		} else if path == "/stream-reset-content" {
			205
		} else {
			304
		}
		return Ok(
			Reply.stream(
				|writer| {
					_ = ResponseWriter.write!(writer, [])
					crash "bodyless writer callback ran"
				},
			).with_status(status),
		)
	}
	if path == "/stream-drain" or path == "/stream-keep-alive" {
		return Ok(
			Sse.reply_with(
				Sse.Options.{ keep_alive: if path == "/stream-keep-alive" { Sse.KeepAlive.Every(25) } else { Sse.KeepAlive.Off } },
				|writer| {
					Sse.send!(writer, Sse.event(Str.from_utf8_lossy(List.repeat(120, 20_000))))?
					Sleep.millis!(60_000)
					crash "drained writer resumed application code"
				},
			),
		)
	}
	if path == "/stream-output" {
		return Ok(
			Reply.stream(
				|writer| {
					ResponseWriter.write!(writer, Str.to_utf8("first"))?
					ResponseWriter.write!(writer, List.repeat(120, 70_000))?
					ResponseWriter.write!(writer, Str.to_utf8("last"))
				},
			),
		)
	}
	if path == "/stream-cancel" {
		return Ok(
			Reply.stream(
				|writer| {
					ResponseWriter.write!(writer, Str.to_utf8("first"))?
					_ = ResponseWriter.write!(writer, List.repeat(120, 70_000))
					crash "cancelled writer resumed application code"
				},
			),
		)
	}
	if path == "/stream-expiry" {
		RequestExecution.limit_with_response!(300_000_000, Respond.to_response(Reply.text("must-not-replace-stream").with_status(504))).map_err(|_| Reply.status(500))?
		return Ok(
			Reply.stream(
				|writer| {
					ResponseWriter.write!(writer, Str.to_utf8("first"))?
					Sleep.millis!(60_000)
					crash "expired streaming callback resumed"
				},
			),
		)
	}
	if path == "/stream-crash" {
		return Ok(
			Reply.stream(
				|writer| {
					ResponseWriter.write!(writer, Str.to_utf8("first"))?
					ResponseWriter.write!(writer, Str.to_utf8("x"))?
					crash "streaming callback failure"
				},
			),
		)
	}
	if path == "/stream-large" {
		return Ok(Reply.stream(|writer| ResponseWriter.write!(writer, List.repeat(120, 4 * 1024 * 1024))))
	}
	if path == "/stream-empty" {
		return Ok(Reply.stream(|writer| ResponseWriter.write!(writer, [])))
	}
	if path == "/execution-unavailable" {
		if RequestExecution.decode_bytes!([], |bytes| bytes) == Err(Unavailable) and RequestExecution.elapsed_nanoseconds!({}) == Err(Unavailable) and RequestExecution.limit_nanoseconds!(0) == Err(Unavailable) and RequestExecution.limit_with_response!(0, Respond.to_response(Reply.text("unavailable"))) == Err(Unavailable) and RequestExecution.limit_with_trailers!(0, []) == Err(Unavailable) {
			return Ok(Reply.text("unavailable"))
		}
		return Err(Reply.status(500))
	}
	if path == "/expiry-zero" {
		RequestExecution.limit_with_response!(0, Respond.to_response(Reply.text("immediate").with_status(504))).map_err(|_| Reply.status(500))?
		crash "zero expiry returned"
	}
	if path == "/expiry-invalid" or path == "/expiry-replace" or path == "/expiry-normal" {
		RequestExecution.limit_with_response!(200_000_000, Respond.to_response(Reply.text("original").with_status(504))).map_err(|_| Reply.status(500))?
		if path == "/expiry-normal" {
			return Ok(Reply.text("normal"))
		}
		if path == "/expiry-invalid" {
			invalid = Respond.to_response(Reply.text("invalid").with_headers([ResponseHeader.{ name: HeaderName.("connection"), value: "close" }]))
			if RequestExecution.limit_with_response!(0, invalid) != Err(InvalidResponse) {
				crash "invalid expiry response accepted"
			}
		} else {
			RequestExecution.limit_with_response!(U64.highest, Respond.to_response(Reply.text("replacement").with_status(503))).map_err(|_| Reply.status(500))?
		}
		Sleep.millis!(60_000)
		crash "expiry response did not cancel execution"
	}

	if path == "/decode-input" {
		large = List.repeat(120, 8 * 1024 * 1024 + path.to_utf8().len())
		if RequestExecution.decode_bytes!(large, |bytes| bytes.len()) != Err(Exhausted) {
			return Err(Reply.status(500))
		}
		owned = RequestExecution.decode_bytes!(path.to_utf8(), |bytes| bytes).map_err(|_| Reply.status(500))?
		if RequestExecution.decode_bytes!([], |bytes| bytes.len()) != Ok(0) {
			return Err(Reply.status(500))
		}
		return Ok(Reply.bytes(owned, "application/octet-stream"))
	}
	if path == "/execution-elapsed" {
		first = RequestExecution.elapsed_nanoseconds!({}).map_err(|_| Reply.status(500))?
		RequestExecution.limit_nanoseconds!(U64.highest).map_err(|_| Reply.status(500))?
		Sleep.millis!(2)
		second = RequestExecution.elapsed_nanoseconds!({}).map_err(|_| Reply.status(500))?
		if second < first {
			crash "elapsed time moved backwards after resumption"
		}
		return Ok(Reply.text(first.to_str()))
	}
	if path == "/execution-zero" or path == "/execution-stale" {
		elapsed = RequestExecution.elapsed_nanoseconds!({}).map_err(|_| Reply.status(500))?
		RequestExecution.limit_nanoseconds!(
			if path == "/execution-zero" {
				0
			} else {
				elapsed
			},
		).map_err(|_| Reply.status(500))?
		crash "expired execution returned to application code"
	}
	if path == "/execution-cap" {
		RequestExecution.limit_nanoseconds!(5_000_000_000).map_err(|_| Reply.status(500))?
		Sleep.millis!(60_000)
		crash "server cap was extended"
	}
	if path == "/execution-limit" {
		RequestExecution.limit_nanoseconds!(500_000_000).map_err(|_| Reply.status(500))?
		RequestExecution.limit_nanoseconds!(U64.highest).map_err(|_| Reply.status(500))?
	}
	if path == "/decode-crash" {
		response = Respond.to_response(Reply.text("decoder allocation failed").with_status(503))
		value = RequestExecution.decode_bytes_with_response!(path.to_utf8(), response, |bytes| {
			if bytes.is_empty() {
				0.U64
			} else {
				crash "HTTP/2 decoder failure"
			}
		}).map_err(|_| Reply.status(500))?
		return Ok(Reply.text(value.to_str()))
	}
	if context.request.path == "/crash" {
		crash "HTTP/2 handler failure"
	}
	if context.request.path == "/debug" {
		label = "HTTP/2 debug"
		dbg label
		return Ok(Reply.text("debug"))
	}
	if context.request.path == "/debug-many" {
		count = debug_countdown(20)
		return Ok(Reply.text(count.to_str()))
	}
	if context.request.path == "/cancel" or context.request.path == "/permit" or context.request.path == "/tcp-cancel" or path == "/execution-limit" {
		key = if path == "/permit" and !context.request.query.is_empty() { Str.from_utf8_lossy(context.request.query) } else { "cancel-key" }
		match Concurrency.acquire!(state.limiter, key, 1) {
			Ok({}) => {}
			Err(_) => return Ok(Reply.text("busy").with_status(429))
		}
	}
	if context.request.path == "/sleep" {
		Sleep.millis!(2)
		Sleep.millis!(2)
	}
	if context.request.path == "/cancel" {
		Sleep.millis!(60000)
		crash "cancelled handler resumed application code"
	}
	if context.request.path == "/tcp" or context.request.path == "/tcp-cancel" or path == "/execution-limit" {
		port = match context.request.body {
			RequestBody.Bytes(bytes) => U16.from_str(Str.from_utf8_lossy(bytes)) ?? 0
			_ => 0
		}
		result = Tcp.with_origin!(
			Tcp.Origin.{ host: "127.0.0.1", port, tls: Tcp.Tls.Off, reuse_idle: Bool.False },
			60_000,
			|connection| {
				bytes = Tcp.read!(connection, 1, 60_000)?
				Tcp.discard!(connection)
				Ok(Str.from_utf8_lossy(bytes))
			},
		)
		if context.request.path == "/tcp-cancel" or path == "/execution-limit" {
			crash "cancelled TCP handler resumed application code"
		}
		return Ok(
			Reply.text(
				match result {
					Ok(text) => text
					Err(_) => "tcp failed"
				},
			),
		)
	}
	answer(state.number, context)
}

answer = |number, context| {
	request = context.request
	if request.path == "/trailers" or request.path == "/empty-trailers" or request.path == "/invalid-trailers" {
		body = if request.path == "/empty-trailers" {
			""
		} else {
			"finite body"
		}
		name = if request.path == "/invalid-trailers" {
			"Content-Length"
		} else {
			"Grpc-Status"
		}
		Ok(Reply.text(body).with_trailers([ResponseHeader.{ name: HeaderName.(name), value: "0" }]))
	} else if request.path == "/id" {
		Ok(Reply.text(request.request_id))
	} else if request.path == "/invalid-response" {
		Ok(Reply.full(Response.{ status: 204, headers: [], body: ResponseBody.Bytes("invalid".to_utf8()) }))
	} else if request.path == "/reject" {
		Err(Reply.text("rejected by Roc").with_status(422).with_headers([ResponseHeader.{ name: HeaderName.("Date"), value: "Sun, 06 Nov 1994 08:49:37 GMT" }]))
	} else {
		version = match request.version {
			Version.Http20 => "h2"
			_ => "wrong-version"
		}
		body = match request.body {
			RequestBody.Bytes(bytes) => Str.from_utf8_lossy(bytes)
			RequestBody.Empty => ""
			RequestBody.Stream(_) => "unexpected-stream"
		}
		Ok(Reply.text("${number.to_str()}|${version}|${body}"))
	}
}

# Exceeds the capture limit without depending on allocator or backend timing.
debug_countdown : U64 -> U64
debug_countdown = |remaining| {
	dbg remaining
	if remaining == 0 {
		0
	} else {
		debug_countdown(remaining - 1) + 1
	}
}

duplex = Handler.duplex({
	begin!: |Model.(model), _head| {
		Concurrency.acquire!(model.limiter, "cancel-key", 1).map_err(|_| Reply.status(429))?
		Ok({ state: { received: 0.U64, remaining: 32768.U64, ended: Bool.False }, status: 200, headers: [], interest: Handler.Interest.Both })
	},
	ready!: |state, event, writer| {
		var $state = state
		match event.input {
			Chunk(bytes) => {
				for byte in bytes {
					if byte != 65 {
						crash "duplex chunk middleware was skipped"
					}
				}
				$state = { ..$state, received: $state.received + List.len(bytes).to_u64() }
			}
			End => {
				$state = { ..$state, ended: Bool.True }
			}
			Idle => {}
			Failed(Handler.StreamEnd.TooLarge) => return Ok(Handler.DuplexNext.Finish([
				ResponseHeader.{ name: HeaderName.("x-result"), value: "too-large" },
				ResponseHeader.{ name: HeaderName.("x-received"), value: HeaderValue.from_str($state.received.to_str()).map_err(|_| StreamClosed)? },
			]))
			Failed(_) => crash "unexpected duplex input failure"
		}
		if event.writable and $state.remaining > 0 {
			count = if $state.remaining > 16384 {
				16384
			} else {
				$state.remaining
			}
			if ResponseWriter.try_write!(writer, List.repeat(120.U8, 16385)) != Err(TooLarge) {
				crash "oversized duplex write accepted"
			}
			match ResponseWriter.try_write!(writer, List.repeat(120.U8, count)).map_err(|_| StreamClosed)? {
				Accepted => {
					$state = { ..$state, remaining: $state.remaining - count }
					if ResponseWriter.try_write!(writer, List.repeat(120.U8, 16385)) != Err(TooLarge) {
						crash "backpressure hid oversized duplex write"
					}
				}
				Pending => {}
			}
		}
		if $state.ended and $state.remaining == 0 {
			Ok(Handler.DuplexNext.Finish([ResponseHeader.{ name: HeaderName.("x-received"), value: HeaderValue.from_str($state.received.to_str()).map_err(|_| StreamClosed)? }]))
		} else {
			interest = if $state.ended {
				Handler.Interest.Write
			} else if $state.remaining == 0 {
				Handler.Interest.Read
			} else {
				Handler.Interest.Both
			}
			Ok(Handler.DuplexNext.Await({ state: $state, interest }))
		}
	},
})
