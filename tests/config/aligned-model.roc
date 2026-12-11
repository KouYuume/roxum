app [program] { pf: platform "../../platform/main.roc" }

import pf.Config
import pf.Handler
import pf.IpAddr
import pf.MethodRouter
import pf.Reply
import pf.Router
import pf.Server

## The boxed payload requires 16-byte alignment and has no nested references.
Model := U128

program = { init!, routes: Router.build(routes, {}) }

init! : {} => Try({ model : Model, listen : Server.ListenOptions }, [StartupErr(Str)])
init! = |{}| {
	settings : { listen : { port : U16, path : Try(Str, [Missing]) } }
	settings = Config.load!("[listen]\nport = 0").map_err(|ConfigErr(message)| StartupErr(message))?
	Ok({
		model: Model.(settings.listen.port.to_u128()),
		listen: {
			endpoint: match settings.listen.path {
				Ok(path) => Server.Endpoint.Unix({ path: path })
				Err(Missing) => Server.Endpoint.Tcp({ address: IpAddr.V4((127, 0, 0, 1)), port: settings.listen.port })
			},
			timeouts: Server.Timeouts.defaults,
			limits: Server.Limits.defaults,
		},
	})
}

routes : Router(Model, [], {})
routes = Router.new.route("/", MethodRouter.get(Handler.stateful(|Model.(port), _context| Ok(Reply.text(port.to_str())))))
