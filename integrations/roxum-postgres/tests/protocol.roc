app [program] { pf: platform "../../../platform/main.roc", pg: "../package/main.roc" }

import pf.Config
import pf.Handler
import pf.MethodRouter
import pf.Reply
import pf.Router
import pf.Secret
import pf.IpAddr
import pf.Server
import pg.Postgres

Model := { db : Postgres.Pool }

program = { init!, routes: Router.build(routes, {}) }

init! : {} => Try({ model : Model, listen : Server.ListenOptions }, [StartupErr(Str)])
init! = |{}| {
	settings : { port : U16, password : Bool }
	settings = Config.load!("port = 1\npassword = false").map_err(|_| StartupErr("config"))?
	password = if settings.password {
		loaded = Secret.from_env!("ROXUM_TEST_PASSWORD").map_err(|_| StartupErr("secret"))?
		Postgres.Password.Secret(loaded)
	} else {
		Postgres.Password.None
	}
	# Reject a timeout outside the server's range before attempting a login.
	match Postgres.pool!(Postgres.Config.{ host: "127.0.0.1", port: settings.port, user: "app", database: "app", password, statement_timeout_milliseconds: 2_147_483_648 }) {
		Err(PostgresInvalidConfig) => {}
		_ => return Err(StartupErr("expected invalid statement timeout"))
	}
	db = Postgres.pool!(Postgres.Config.{ host: "127.0.0.1", port: settings.port, user: "app", database: "app", password, maximum_connections: 1, statement_timeout_milliseconds: 100 }).map_err(|_| StartupErr("pool"))?
	Ok({
		model: { db },
		listen: {
			endpoint: Server.Endpoint.Tcp({ address: IpAddr.V4((127, 0, 0, 1)), port: 0 }),
			timeouts: Server.Timeouts.defaults,
			limits: Server.Limits.defaults,
			threads: Server.Threads.Fixed(1),
		},
	})
}

routes : Router(Model, [], {})
routes = Router.new
	.route("/parameter-limit", MethodRouter.get(Handler.effectful(|model, _context| {
		# The first count that cannot fit in Bind must fail before either statement is sent.
		params = List.repeat(Postgres.Param.Null, 65_536)
		rows : Try(List({ one : I32 }), _)
		rows = Postgres.query!(model.db, "SELECT 1 AS one", params)
		match rows {
			Err(PostgresTooManyParameters) => {}
			_ => return Ok(Reply.text("unexpected query result"))
		}
		match Postgres.execute!(model.db, "SELECT 2", params) {
			Err(PostgresTooManyParameters) => {}
			_ => return Ok(Reply.text("unexpected execute result"))
		}
		match Postgres.execute!(model.db, "SELECT 3", []) {
			Ok(_) => Ok(Reply.text("ok"))
			Err(_) => Ok(Reply.text("connection unusable"))
		}
	})))
	.route("/cleanup", MethodRouter.get(Handler.effectful(|model, _context| {
		result = Postgres.transaction!(model.db, |outer| Postgres.transaction!(outer, |_inner| Err(Refused)))
		match result {
			Err(PostgresQueryFailed({ code, .. })) => Ok(Reply.text(code))
			_ => Ok(Reply.text("unexpected cleanup result"))
		}
	})))
	.route(
		"/",
		MethodRouter.get(
			Handler.effectful(
				|model, _context| {
					result = Postgres.execute!(model.db, "SELECT 1", [])
					text = match result {
						Ok(_) => "ok"
						Err(PostgresLoginFailed(_)) => "login-failed"
						Err(PostgresTimedOut) => "timed-out"
						Err(_) => "other-error"
					}
					Ok(Reply.text(text))
				},
			),
		),
	)
