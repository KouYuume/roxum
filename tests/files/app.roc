app [program] { pf: platform "../../platform/main.roc", cors: "../../integrations/roxum-cors/package/main.roc" }

import cors.Cors
import pf.Compression
import pf.ResponseWriter

import pf.Config
import pf.FileRoot
import pf.Files
import pf.Handler
import pf.HeaderValue
import pf.MethodRouter
import pf.Middleware
import pf.Reply
import pf.ResponseHeader
import pf.HeaderName
import pf.RouteContext
import pf.Router
import pf.IpAddr
import pf.Server

## Serves `public/` from the working directory, which the test prepares
##, with `Reply.file` and `Files.serve`, and once more with
## its precompressed files.
Model := { public : FileRoot, precompressed : FileRoot }

program = { init!, routes: Router.build(routes, {}) }

init! : {} => Try({ model : Model, listen : Server.ListenOptions }, [StartupErr(Str)])
init! = |{}| {
	settings : { http2 : Bool, single_writer : Bool }
	settings = Config.load!("http2 = false\nsingle_writer = false").map_err(|ConfigErr(message)| StartupErr(message))?
	public = match Files.open_root!("public") {
		Ok(root) => root
		Err(_) => return Err(StartupErr("public cannot be opened"))
	}
	precompressed = match Files.open_root_with!("public", Files.RootOptions.{ precompressed: [Files.Precompressed.Brotli, Files.Precompressed.Gzip] }) {
		Ok(root) => root
		Err(_) => return Err(StartupErr("public cannot be opened"))
	}
	Ok({
		model: { public, precompressed },
		listen: {
			endpoint: Server.Endpoint.Tcp({ address: IpAddr.V4((127, 0, 0, 1)), port: 0 }),
			access_log: if settings.http2 {
				Server.AccessLog.JsonLinesWithPath
			} else {
				Server.AccessLog.Off
			},
			protocol: if settings.http2 {
				Server.Protocol.Http2
			} else {
				Server.Protocol.Http1
			},
			timeouts: Server.Timeouts.defaults,
			limits: {
				..Server.Limits.defaults,
				maximum_streams: if settings.single_writer {
					Server.Count.Fixed(1)
				} else {
					Server.Count.Auto
				},
			},
		},
	})
}

cors_routes : Router(Model, [], {})
cors_routes =
	Router.new
		.route("/files/{*path}", MethodRouter.get(Files.serve(|model| model.public)))
		.route("/stream", MethodRouter.get(Handler.static(|{}| Reply.stream(|writer| ResponseWriter.write!(writer, "stream".to_utf8())))))
		.route("/gzip", MethodRouter.get(Handler.static(|{}| Reply.text("finite"))).layer(Compression.layer(Compression.Options.{ above_bytes: 0 })))
		.layer(Cors.layer({ ..Cors.defaults, origins: Exact(["https://app.example"]) }))

routes : Router(Model, [], {})
routes =
	Router.new
		.nest("/cors", cors_routes)
		.route("/manual/%2F", MethodRouter.get(Handler.stateful(manual)))
		.route("/manual/%2F/", MethodRouter.get(Handler.stateful(manual)))
		.route("/manual/chapter%2F", MethodRouter.get(Handler.stateful(manual)))
		.route("/manual/chapter%2F/", MethodRouter.get(Handler.stateful(manual)))
		.route("/files/{*path}", MethodRouter.get(Handler.stateful(serve)))
		.route("/dated/{*path}", MethodRouter.get(Handler.stateful(serve_dated)))
		.route("/typed/{*path}", MethodRouter.get(Handler.stateful(serve_typed)))
		.route("/override/{*path}", MethodRouter.get(Handler.stateful(serve_override)))
		.route(
			"/plain/{*path}",
			MethodRouter.get(Handler.stateful(filtered))
				.layer(Compression.layer(Compression.Options.{ above_bytes: 0 }))
				.layer([Middleware.Stage.BeforeBody(|_model, head| {
					headers = head.headers.drop_if(|h| negotiation_field(h.name))
					Ok({ ..head, headers })
				})]),
		)
		.route("/quick", MethodRouter.get(Handler.static(|{}| Reply.text("quick"))))
		.route("/serve/{*path}", MethodRouter.get(Files.serve(|model| model.public)))
		.route("/pre/{*path}", MethodRouter.get(Files.serve(|model| model.precompressed)))

manual : Model, RouteContext({}) -> Try(Reply, Reply)
manual = |model, _context| Ok(Reply.file(model.public, "sub"))

serve : Model, RouteContext({}) -> Try(Reply, Reply)
serve = |model, context| Ok(Reply.file(model.public, path_of(context)))

serve_dated : Model, RouteContext({}) -> Try(Reply, Reply)
serve_dated = |model, context| {
	path = path_of(context)
	value : HeaderValue
	value = if path == "a.txt" {
		"Tue, 14 Nov 2023 22:13:19 GMT"
	} else {
		"\t Tue, 14 Nov 2023 22:13:19 GMT \t"
	}
	Ok(Reply.file(model.public, path).with_headers([ResponseHeader.{ name: HeaderName.("Date"), value }]))
}

## The app controls the content type, but the selected file supplies both validators.
serve_typed : Model, RouteContext({}) -> Try(Reply, Reply)
serve_typed = |model, context| {
	value : HeaderValue
	value = "application/x-test"
	Ok(
		Reply.file(model.public, path_of(context))
			.with_headers([ResponseHeader.{ name: HeaderName.("content-type"), value }])
			.replace_headers([
				ResponseHeader.{ name: HeaderName.("ETag"), value: "\"app\"" },
				ResponseHeader.{ name: HeaderName.("Last-Modified"), value: "Thu, 01 Jan 1970 00:00:00 GMT" },
			]),
	)
}

path_of : RouteContext({}) -> Str
path_of = |context|
	match List.first(context.path_params) {
		Ok(param) => param.value
		Err(_) => ""
	}

serve_override : Model, RouteContext({}) -> Try(Reply, Reply)
serve_override = |model, context|
	Ok(Reply.file(model.public, path_of(context)).replace_headers([
		ResponseHeader.{ name: HeaderName.("LoCaTiOn"), value: "/custom" },
		ResponseHeader.{ name: HeaderName.("CoNtEnT-RaNgE"), value: "bytes 0-2/8" },
	]))

negotiation_field = |name| ["range", "if-none-match", "accept-encoding"].contains(HeaderName.inner(name))

filtered : Model, RouteContext({}) -> Try(Reply, Reply)
filtered = |model, context| {
	removed = !context.request.headers.any(|h| negotiation_field(h.name))
	value : HeaderValue
	value = if removed { "absent" } else { "present" }
	Ok(Reply.file(model.public, path_of(context)).with_headers([ResponseHeader.{ name: HeaderName.("x-handler-saw"), value }]))
}
