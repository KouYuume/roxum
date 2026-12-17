app [program] { pf: platform "../../../platform/main.roc" }

import pf.Handler
import pf.MethodRouter
import pf.Reply
import pf.Path
import pf.Router
import pf.IpAddr
import pf.Server

Model := {}

handler = Handler.static(|{}| Reply.status(200))

routes : Router(Model, [], {})
routes = Router.route(Router.new, Path.pattern(Path.new("/files/{*rest}/more")), MethodRouter.get(handler))

program = { init!, routes: Router.build(routes, {}) }

init! : {} => Try({ model : Model, listen : Server.ListenOptions }, [StartupErr(Str)])
init! = |{}| Ok({ model: {}, listen: { endpoint: Server.Endpoint.Tcp({ address: IpAddr.V4((127, 0, 0, 1)), port: 0 }), timeouts: Server.Timeouts.defaults, limits: Server.Limits.defaults } })
