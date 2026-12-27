app [program] { pf: platform "../../platform/main.roc" }

import ItemRoutes
import ProtectedRoutes
import pf.IpAddr
import pf.Method
import pf.Middleware
import pf.Reply
import pf.Request
import pf.RequestBody
import pf.ResponseBody
import pf.Router
import pf.Server
import pf.Version
import pf.RemoteAddr

Model : {}

program = { init!, routes: Router.build(ItemRoutes.routes, {}) }

init! : {} => Try({ model : {}, listen : Server.ListenOptions }, [StartupErr(Str)])
init! = |{}| {
	request = {
		method: Method.GET,
		version: Version.Http11,
		raw_target: "/lists/tools/search?q=roc".to_utf8(),
		path: "/lists/tools/search",
		query: "q=roc".to_utf8(),
		headers: [],
		body: RequestBody.Empty,
		remote_addr: RemoteAddr.Unix,
		request_id: "test",
	}
	observed : Router(Model, [], {})
	observed = ItemRoutes.routes
		.before_routing(|_model, head| if List.is_empty(head.path_params) { Ok(head) } else { Err(Reply.status(500)) })
		.layer([
			Middleware.Stage.BeforeBody(|_model, head| match head.path_params {
				[param] if param.name == "list" and param.value == "tools" => Ok(head)
				_ => Err(Reply.status(500))
			}),
			Middleware.Stage.AfterHandler(|_model, head, reply| match head.path_params {
				[param] if param.name == "list" and param.value == "tools" => reply
				_ => Reply.status(500)
			}),
		])
	answered = Router.dispatch_with_route!(observed, {}, {}, Request.(request))
	if !answered.route.is_ok() or answered.route != Ok("/lists/{list}/search") {
		return Err(StartupErr("search should report the registered pattern"))
	}
	ok = answered.response
	body_matches = match ok.body {
		ResponseBody.Bytes(bytes) => bytes == "searching tools for roc, page 1\n".to_utf8()
		ResponseBody.Empty => Bool.False
	}
	if ok.status != 200 or !body_matches {
		return Err(StartupErr("search should return the matching list and query"))
	}
	missing = Router.dispatch!(ItemRoutes.routes, {}, {}, Request.{ ..request, raw_target: request.path.to_utf8(), query: [] })
	if missing.status != 400 {
		return Err(StartupErr("missing search query should return 400"))
	}

	unmatched = Router.dispatch_with_route!(ItemRoutes.routes, {}, {}, Request.{ ..request, raw_target: "/unknown".to_utf8(), path: "/unknown", query: [] })
	if !unmatched.route.is_err() or unmatched.response.status != 404 {
		return Err(StartupErr("the default 404 should have no route"))
	}

	private_path = "/private"
	rejected = Router.dispatch!(ProtectedRoutes.routes, {}, {}, Request.{ ..request, raw_target: private_path.to_utf8(), path: private_path, query: [] })
	if rejected.status != 401 {
		return Err(StartupErr("private route should require an API key"))
	}

	Ok({
		model: {},
		listen: {
			endpoint: Server.Endpoint.Tcp({ address: IpAddr.V4((127, 0, 0, 1)), port: 0 }),
			timeouts: Server.Timeouts.defaults,
			limits: Server.Limits.defaults,
		},
	})
}
