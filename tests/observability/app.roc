app [program] { pf: platform "../../platform/main.roc" }

import "config/base.toml" as base_text : Str
import pf.Compression
import pf.Config
import pf.Handler
import pf.Instant
import pf.MethodRouter
import pf.Middleware
import pf.Reply
import pf.Response
import pf.ResponseBody
import pf.ResponseWriter
import pf.RouteContext
import pf.Router
import pf.IpAddr
import pf.Server
import pf.Sleep
import pf.Tcp

## One worker with the access log mode and the queue timeout from the
## settings. Its routes answer in each way an access log line tells apart:
## a matched route, a nested one, an error reply, a stream, a crash, and the
## custom fallback. `/busy/{milliseconds}` keeps the Roc thread computing,
## so a request queued behind it waits past the queue timeout.
## `/wait/{milliseconds}` asks the test's delay server through a pool, as an
## outbound call does.
Settings : {
	access_log : Str,
	queue_timeout_milliseconds : U64,
	write_timeout_milliseconds : U64,
	metrics_port : U64,
	delay_port : U16,
}

Model := { delay : Tcp.Pool }

program = { init!, routes: Router.build(routes, {}) }

init! : {} => Try({ model : Model, listen : Server.ListenOptions }, [StartupErr(Str)])
init! = |{}| {
	settings : Settings
	settings = Config.load!(base_text).map_err(|ConfigErr(message)| StartupErr(message))?
	access_log =
		if settings.access_log == "json_lines" {
			Server.AccessLog.JsonLines
		} else if settings.access_log == "json_lines_with_path" {
			Server.AccessLog.JsonLinesWithPath
		} else {
			Server.AccessLog.Off
		}
	metrics =
		if settings.metrics_port == 0 {
			Server.Metrics.Off
		} else {
			Server.Metrics.Listen(Server.Endpoint.Tcp({ address: IpAddr.V4((127, 0, 0, 1)), port: U64.to_u16_wrap(settings.metrics_port) }))
		}
	delay = Tcp.pool!(Tcp.PoolOptions.{ host: "127.0.0.1", port: settings.delay_port, maximum_connections: 4 }).map_err(|_| StartupErr("pool"))?
	Ok({
		model: { delay },
		listen: Server.ListenOptions.{
			endpoint: Server.Endpoint.Tcp({ address: IpAddr.V4((127, 0, 0, 1)), port: 0 }),
			timeouts: { ..Server.Timeouts.defaults, response_write_milliseconds: settings.write_timeout_milliseconds },
			limits: Server.Limits.{
				queue_timeout_milliseconds: settings.queue_timeout_milliseconds,
			},
			threads: Server.Threads.Fixed(1),
			access_log,
			metrics,
		},
	})
}

routes : Router(Model, [], {})
routes =
	Router.new
		.route("/users/%7Bid%7D", MethodRouter.get(Handler.static(|{}| Reply.text("literal\n"))))
		.route("/users/{id}", MethodRouter.get(Handler.static(|{}| Reply.text("user\n"))))
		.nest("/api/{tenant}", Router.new.route("/items/{id}", MethodRouter.get(Handler.static(|{}| Reply.text("item\n")))))
		.route("/teapot", MethodRouter.get(Handler.pure(teapot)))
		.route("/stream", MethodRouter.get(Handler.static(|{}| Reply.stream(|writer| write_chunks!(writer, 2)))))
		.route("/large-buffered", MethodRouter.get(Handler.static(|{}| Reply.bytes(List.repeat(120, 4 * 1024 * 1024), "application/octet-stream"))))
		.route("/large-stream", MethodRouter.get(Handler.static(|{}| Reply.stream(write_large!))))
		.route("/crash-after-write", MethodRouter.get(Handler.static(|{}| Reply.stream(crash_after_failed_write!))))
		.route("/stream-crash/{id}", MethodRouter.get(Handler.static(|{}| Reply.stream(crash_after_chunk!))))
		.route(
			"/stream/{id}",
			MethodRouter.get(Handler.static(|{}| Reply.stream_with(ResponseWriter.Options.{ ends_on_drain: Bool.True }, write_and_wait!)))
				.layer(Compression.layer(Compression.Options.{})),
		)
		# Both a rejection by the first layer and a replacement after the
		# handler keep the matched route in the access log.
		.route(
			"/blocked/{id}",
			MethodRouter.get(Handler.static(|{}| Reply.status(200)))
				.layer([Middleware.Stage.BeforeBody(|_model, _head| Err(Reply.status(403)))]),
		)
		.route("/denied", MethodRouter.get(Handler.static(|{}| Reply.status(405))))
		.route("/replaced", MethodRouter.get(Handler.static(|{}| Reply.text("inner\n"))).layer([Middleware.Stage.AfterHandler(|_model, _head, _reply| Reply.text("replaced\n"))]))
		.route("/crash", MethodRouter.get(Handler.pure(crash_reply)))
		.route("/busy/{milliseconds}", MethodRouter.get(Handler.effectful(busy!)))
		.route("/wait/{milliseconds}", MethodRouter.get(Handler.effectful(wait!)))
		.fallback(
			|reason, _model, head|
				match reason {
					Router.Unmatched.NotFound => Ok(Reply.text("fallback\n").with_status(404))
					Router.Unmatched.MethodNotAllowed(_) => Ok(Reply.status(if head.path == "/denied" { 404 } else { 405 }))
					Router.Unmatched.BadPath => Ok(Reply.status(400))
				},
		)

teapot : RouteContext({}) -> Try(Reply, Reply)
teapot = |_context| Err(Reply.text("teapot\n").with_status(418))

crash_reply : RouteContext({}) -> Try(Reply, Reply)
crash_reply = |_context| crash "observability test crash"

## `remaining` chunks of `abc`.
write_chunks! : ResponseWriter, U64 => Try({}, [StreamClosed])
write_chunks! = |writer, remaining|
	if remaining == 0 {
		Ok({})
	} else {
		ResponseWriter.write!(writer, "abc".to_utf8())?
		write_chunks!(writer, remaining - 1)
	}

write_large! : ResponseWriter => Try({}, [StreamClosed])
write_large! = |writer| ResponseWriter.write!(writer, List.repeat(120, 4 * 1024 * 1024))

crash_after_failed_write! : ResponseWriter => Try({}, [StreamClosed])
crash_after_failed_write! = |writer|
	match write_large!(writer) {
		Ok({}) => Ok({})
		Err(StreamClosed) => crash "writer crashed after failed write"
	}

crash_after_chunk! : ResponseWriter => Try({}, [StreamClosed])
crash_after_chunk! = |writer| {
	write_chunks!(writer, 1)?
	crash "stream writer crash"
}

## Keep the writer suspended until the client disconnects or the worker drains.
write_and_wait! : ResponseWriter => Try({}, [StreamClosed])
write_and_wait! = |writer| {
	write_chunks!(writer, 2)?
	Sleep.millis!(60_000)
	Ok({})
}

milliseconds_of : RouteContext({}) -> U64
milliseconds_of = |context|
	match List.first(context.path_params) {
		Ok(param) => U64.from_str(param.value) ?? 0
		Err(_) => 0
	}

## Asks the delay server to answer after `milliseconds`.
wait! : Model, RouteContext({}) => Try(Reply, Reply)
wait! = |model, context| {
	answer = Tcp.with!(
		model.delay,
		|connection| {
			Tcp.write!(connection, "${milliseconds_of(context).to_str()}\n".to_utf8(), 60_000)?
			Tcp.read!(connection, 64, 60_000)
		},
	)
	match answer {
		Ok(_) => Ok(Reply.text("waited\n"))
		Err(_) => Ok(Reply.text("failed\n"))
	}
}

## Computes until `milliseconds` have passed, holding the Roc thread.
busy! : Model, RouteContext({}) => Try(Reply, Reply)
busy! = |_model, context| {
	milliseconds = milliseconds_of(context)
	started = Instant.now!({})
	var $spins = 0
	while Instant.nanoseconds_between(started, Instant.now!({})) < milliseconds * 1_000_000 {
		$spins = $spins + 1
	}
	Ok(Reply.text("busy\n"))
}
