app [program] { pf: platform "../../platform/main.roc" }

import pf.Compression
import pf.Config
import pf.FileRoot
import pf.Files
import pf.Handler
import pf.HeaderName
import pf.HeaderValue
import pf.HttpError
import pf.MethodRouter
import pf.Reply
import pf.ResponseHeader
import pf.ResponseWriter
import pf.RouteContext
import pf.Router
import pf.IpAddr
import pf.Server
import pf.Sleep
import pf.Status

## Responses with and without `Compression.layer`: bodies in memory
##, bodies written as they go, and files. The test prepares
## `public/` in the working directory.
Model := { public : FileRoot, precompressed : FileRoot }

program = { init!, routes: Router.build(routes, {}) }

init! : {} => Try({ model : Model, listen : Server.ListenOptions }, [StartupErr(Str)])
init! = |{}| {
	settings : { http2 : Bool }
	settings = Config.load!("http2 = false").map_err(|ConfigErr(message)| StartupErr(message))?
	public = match Files.open_root!("public") {
		Ok(root) => root
		Err(_) => return Err(StartupErr("public cannot be opened"))
	}
	precompressed = match Files.open_root_with!("public", Files.RootOptions.{ precompressed: [Files.Precompressed.Gzip] }) {
		Ok(root) => root
		Err(_) => return Err(StartupErr("public cannot be opened"))
	}
	Ok({
		model: { public, precompressed },
		listen: {
			endpoint: Server.Endpoint.Tcp({ address: IpAddr.V4((127, 0, 0, 1)), port: 0 }),
			protocol: if settings.http2 {
				Server.Protocol.Http2
			} else {
				Server.Protocol.Http1
			},
			timeouts: Server.Timeouts.defaults,
			limits: Server.Limits.defaults,
		},
	})
}

compressed : Handler(Model, [], {}) -> MethodRouter(Model, [], {})
compressed = |handler| MethodRouter.get(handler).layer(Compression.layer(Compression.Options.{}))

compressed_media : Str -> MethodRouter(Model, [], {})
compressed_media = |media|
	compressed(Handler.static(|{}| Reply.text(tagged_body).replace_headers([header("content-type", media)])))

tagged_body : Str
tagged_body = repeat("01234567", 16)

strong_tag : ResponseHeader
strong_tag = header("ETag", "\"one\"")

trailing_etag : RouteContext({}) -> Try(Reply, Reply)
trailing_etag = |context| {
	param = List.first(context.path_params).map_err(|_| Reply.status(400))?
	length = U64.from_str(param.value).map_err(|_| Reply.status(400))?
	if length > 16_384 {
		return Err(Reply.status(400))
	}
	opaque = Str.from_utf8_lossy(List.repeat('x', length))
	Ok(Reply.text(tagged_body).with_trailers([header("ETag", "\"${opaque}\"")]))
}

partial_body : Str
partial_body = repeat("01234567", 8)

partial : Reply -> Reply
partial = |reply|
	reply.with_status(206).with_headers([header("Content-Range", "bytes 0-63/128"), header("x-test", "kept"), strong_tag])

multipart_body : Str
multipart_body = Str.join_with(
	[
		"--roxum\r\nContent-Type: text/plain\r\nContent-Range: bytes 0-1/128\r\n\r\n01",
		"--roxum\r\nContent-Type: text/plain\r\nContent-Range: bytes 126-127/128\r\n\r\n67",
		"--roxum--\r\n",
	],
	"\r\n",
)

no_body_stream : Status -> MethodRouter(Model, [], {})
no_body_stream = |status| compressed(Handler.static(|{}| Reply.stream(|writer| ResponseWriter.write!(writer, "ignored".to_utf8())).with_status(status)))

no_body_file : Status -> MethodRouter(Model, [], {})
no_body_file = |status|
	compressed(
		Handler.stateful(
			|model, _|
				Ok(Reply.file(model.public, "page.html").with_status(status).with_headers([header("vary", "origin")])),
		),
	)

routes : Router(Model, [], {})
routes =
	Router.new
		.route("/json", compressed(Handler.static(|{}| Reply.bytes(json.to_utf8(), "application/json"))))
		.route("/large", compressed(Handler.static(|{}| Reply.text(repeat("roxum compresses this line. ", 16)))))
		.route("/etag", compressed(Handler.static(|{}| Reply.text(tagged_body).with_headers([strong_tag]))))
		# The inner threshold allows this body. The outer one alone would skip it.
		.route(
			"/etag/nested",
			MethodRouter.get(Handler.static(|{}| Reply.text(tagged_body).with_headers([strong_tag])))
				.layer(Compression.layer(Compression.Options.{ above_bytes: 128 }))
				.layer(Compression.layer(Compression.Options.{})),
		)
		.route("/etag/weak", compressed(Handler.static(|{}| Reply.text(tagged_body).with_headers([header("etag", "W/\"two\"")]))))
		.route("/etag/trailer/{length}", compressed(Handler.pure(trailing_etag)))
		.route(
			"/etag/stream",
			compressed(Handler.static(|{}| Reply.stream(|writer| ResponseWriter.write!(writer, tagged_body.to_utf8())).with_headers([strong_tag]))),
		)
		.route("/partial", compressed(Handler.static(|{}| partial(Reply.text(partial_body)))))
		.route(
			"/multipart",
			compressed(Handler.static(|{}| Reply.bytes(multipart_body.to_utf8(), "multipart/byteranges; boundary=roxum").with_status(206))),
		)
		.route(
			"/stream/206",
			compressed(Handler.static(|{}| partial(Reply.stream(|writer| ResponseWriter.write!(writer, partial_body.to_utf8()))))),
		)
		.route("/small", compressed(Handler.static(|{}| Reply.text("short"))))
		.route("/image", compressed(Handler.static(|{}| Reply.bytes(json.to_utf8(), "image/png"))))
		.route("/svg", compressed(Handler.static(|{}| Reply.text(json).replace_headers([header("content-type", "image/svg+xml")]))))
		.route("/svg-extra", compressed(Handler.static(|{}| Reply.bytes(json.to_utf8(), "image/svg+xml-extra"))))
		.route("/events-x", compressed(Handler.static(|{}| Reply.bytes(json.to_utf8(), "text/event-stream-x"))))
		.route("/events-ows", compressed_media("text/event-stream \t; charset=utf-8"))
		.route("/events-nbsp", compressed_media("text/event-stream\u(A0)"))
		.route("/grpc-ows", compressed_media("application/grpc \t; charset=utf-8"))
		.route("/grpc-nbsp", compressed_media("application/grpc\u(A0)"))
		.route("/grpc", compressed(Handler.static(|{}| Reply.bytes(json.to_utf8(), "application/grpc+proto"))))
		.route("/grpcatalog", compressed(Handler.static(|{}| Reply.bytes(json.to_utf8(), "application/grpcatalog"))))
		.route("/encoded", compressed(Handler.static(|{}| Reply.text(json).with_headers([header("content-encoding", "br"), strong_tag]))))
		.route("/error", compressed(Handler.pure(|_context| Err(Reply.error(HttpError.bad_request(json))))))
		.route(
			"/narrow",
			MethodRouter.get(Handler.static(|{}| Reply.text(json)))
				.layer(Compression.layer(Compression.Options.{ above_bytes: 100_000 })),
		)
		.route("/plain", MethodRouter.get(Handler.static(|{}| Reply.text(json))))
		.route("/stream", compressed(Handler.static(|{}| Reply.stream(|writer| write_parts!(writer, 1)) |> typed("text/plain"))))
		.route("/stream/204", no_body_stream(204))
		.route("/stream/205", no_body_stream(205))
		.route("/stream/304", no_body_stream(304))
		.route("/events", compressed(Handler.static(|{}| Reply.stream(|writer| write_parts!(writer, 1)) |> typed("text/event-stream"))))
		.route("/beats", compressed(Handler.static(|{}| Reply.stream_with(beating, |writer| write_and_wait!(writer)) |> typed("text/plain"))))
		.route(
			"/marked",
			compressed(Handler.stateful(|model, _|
				Ok(Reply.file(model.public, "page.html").with_headers([
					header("ETag", "\"app\""),
					header("Last-Modified", "Thu, 01 Jan 1970 00:00:00 GMT"),
					header("x-test", "kept"),
				])),
			)),
		)
		.route("/file-204", no_body_file(204))
		.route("/file-205", no_body_file(205))
		.route("/file-304", no_body_file(304))
		.route("/file/{*path}", compressed(Files.serve(|model| model.public)))
		.route("/pre/{*path}", compressed(Files.serve(|model| model.precompressed)))

## Three parts 300 ms apart.
write_parts! : ResponseWriter, U64 => Try({}, [StreamClosed])
write_parts! = |writer, number|
	if number > 3 {
		Ok({})
	} else {
		ResponseWriter.write!(writer, "part ${number.to_str()} ${repeat("of a stream that compresses well. ", 8)}\n".to_utf8())?
		Sleep.millis!(300)
		write_parts!(writer, number + 1)
	}

beating : ResponseWriter.Options
beating = ResponseWriter.Options.{
	keep_alive: ResponseWriter.KeepAlive.Every({ milliseconds: 100, bytes: "beat\n".to_utf8() }),
	ends_on_drain: Bool.True,
}

## One part, then quiet until the server drains.
write_and_wait! : ResponseWriter => Try({}, [StreamClosed])
write_and_wait! = |writer| {
	ResponseWriter.write!(writer, "first\n".to_utf8())?
	Sleep.millis!(60_000)
	ResponseWriter.write!(writer, "never\n".to_utf8())
}

json : Str
json = "{\"items\":[${repeat("{\"name\":\"roxum\",\"kind\":\"server\"},", 200)}{}]}"

repeat : Str, U64 -> Str
repeat = |text, count| if count == 0 { "" } else { text.concat(repeat(text, count - 1)) }

header : Str, Str -> ResponseHeader
header = |name, text| {
	value : HeaderValue
	value = match HeaderValue.from_str(text) {
		Ok(valid) => valid
		Err(_) => "invalid"
	}
	ResponseHeader.{ name: HeaderName.(name), value }
}

typed : Reply, Str -> Reply
typed = |reply, media| reply.with_headers([header("content-type", media)])
