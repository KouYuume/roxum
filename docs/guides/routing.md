# Routing

A `Router(model, tag, provided)` maps request paths and methods to handlers. It is an immutable value built when the
app is compiled, so a mistake such as a duplicate route stops the build instead of surfacing at run time.

`tag` is the type of the [tags](middleware.md#tags-and-provided-values) routes carry, and `provided` the type of the
values layers leave for handlers. An app with neither writes `Router(Model, [], {})`. `Router.build` closes a router
for the platform, with the value `provided` starts from for each request:
`program = { init!, routes: Router.build(routes, {}) }`.

The code on this page is from [`tests/guide/routing.roc`](../../tests/guide/routing.roc); `zig build test-m13b`
builds it and checks the behavior described here.

## Routes

```roc
routes : Router(Model, [], {})
routes =
	Router.new
		.route("/", MethodRouter.get(Handler.static(|{}| Reply.text("home\n"))))
		.route(
			"/users/{id}",
			MethodRouter.methods([
				MethodRouter.get(Handler.pure(show_user)),
				MethodRouter.delete(Handler.pure(delete_user)),
			]),
		)
		.route("/users/me", MethodRouter.get(Handler.static(|{}| Reply.text("me\n"))))
		.route("/files/{*rest}", MethodRouter.get(Handler.pure(show_file)))
		.nest("/api", api)
		.fallback(
			|reason, _model, _head|
				match reason {
					Router.Unmatched.NotFound => Ok(Reply.text("nothing here\n").with_status(404))
					Router.Unmatched.MethodNotAllowed(_) => Ok(Reply.status(405))
					Router.Unmatched.BadPath => Ok(Reply.status(400))
				},
		)

api : Router(Model, [], {})
api =
	Router.new
		.route("/health", MethodRouter.get(Handler.static(|{}| Reply.text("ok\n"))))
```

### Patterns

| Segment | Matches | Example |
|---|---|---|
| `users` | exactly that segment | `/users` |
| `{id}` | one segment, available as the parameter `id` | `/users/42` |
| `{*rest}` | the rest of the path, not empty; must be last | `/files/docs/a.txt` gives `rest` = `docs/a.txt` |

When several patterns match, a static segment beats a parameter, and a parameter beats a catch-all. The order in
which routes are added does not matter: `/users/me` above wins over `/users/{id}` although it is added later. Two
routes with the same shape and method are a conflict.

A trailing slash counts: `/users` and `/users/` are different paths, and `/files` and `/files/` do not match
`/files/{*rest}`. [`roxum-normalize-path`](../../integrations/roxum-normalize-path/README.md) removes trailing slashes
before routing, for an app that wants that.

The router splits paths on `/` before comparing static segments. It decodes percent escapes in both the pattern
and the request, including reserved characters such as `%40` (`@`) and `%3A` (`:`) and UTF-8 sequences such as
`%C3%A9` (`é`). For example, `/users/%40me` reaches the static route `/users/@me` and runs its layers even when
`/users/{id}` also matches.

Two escapes stay encoded in uppercase hex during matching. An encoded slash (`%2F`) cannot split a segment,
and an encoded percent sign (`%25`) stays distinct from a literal `%`. If decoding would produce invalid UTF-8
(for example, `%FF`), the router uses the original segment for static matching.

When a normalized static segment starts with `{` or ends with `}`, `Router.route_patterns` and
`Router.dispatch_with_route!` escape its braces as `%7B` and `%7D`. This keeps a literal segment such as
`%7Bid%7D` distinct from a parameter such as `{id}` in the reported pattern.

`Router.dispatch_with_route!` returns a record whose `route` field has type
`Try(Str, [Unrouted])`. For example, a match for `/users/42` can return
`Ok("/users/{id}")`. A custom NotFound fallback reports `Ok("fallback")`.
The default 404 and a method mismatch report `Err(Unrouted)`.

Static patterns and paths passed to `Router.probe` retain malformed escapes such as `%GG` during static matching.
The HTTP server rejects request targets containing malformed escapes before routing.
For links, `Path.new` rejects malformed escapes. `Path.url` writes a literal `?` as `%3F` so the server
keeps it in the path.

A static pattern segment cannot be `.` or `..`. The pattern `*` matches only `OPTIONS *`. The pattern `/*` is an ordinary path.

`Router.route` crashes on an invalid or conflicting pattern. Because `routes` is a top-level value, that crash is a
compile-time error that shows the message. `Router.try_route` returns the error instead.

### Parameters

Handlers find parameters in `context.path_params`, a list of `{ name, value }` with percent-decoding applied. A value
that does not decode to UTF-8, or that would decode to NUL or to a `.` or `..` segment (`%2e%2e`, `..%2F`), is
answered with 400 before the handler runs, so a decoded value is never a path-traversal step. A value can still contain `/` (from `%2F`); join it into a
file path only after checking it against what your handler expects:

```roc
show_user : RouteContext({}) -> Try(Reply, Reply)
show_user = |context| Ok(Reply.text("user ${param(context, "id")}\n"))

param : RouteContext({}), Str -> Str
param = |context, name|
	match List.first(List.keep_if(context.path_params, |p| p.name == name)) {
		Ok(found) => found.value
		Err(_) => ""
	}
```

[Extractors](extractors.md) do this with an error reply for a missing parameter, and `Extract.Path` converts the value
to the field's type.

To build a link to a route from the same pattern, see [`Path`](responses.md#links-to-a-route).

## Methods

`MethodRouter.get`, `post`, `put`, `delete`, `patch`, `head`, `options`, and `query` each register one method;
`MethodRouter.methods` lists them for one path.

The router picks the path first and then the method:

- `HEAD` uses the `GET` handler when there is no explicit `HEAD` handler, and the host sends no body
- a path that exists without the requested method answers `405 Method Not Allowed` with an `Allow` field listing
  the methods it has (for `POST /users/42` above: `Allow: GET, HEAD, DELETE`)
- a path that does not exist answers `404`, or runs the fallback

`OPTIONS` is not answered automatically; register it when you need it. The host rejects `CONNECT`, `TRACE`, and any
other unsupported method before Roc code runs. HTTP/1 returns `501`. HTTP/2 resets the stream.

`MethodRouter.get(handler).tags([...])` gives a handler [tags](middleware.md#tags-and-provided-values) for layers to read.

## Composing routers

- `Router.nest(parent, "/api", child)` mounts `child` under a prefix: `/api/health` above
- `Router.merge(left, right)` combines two routers at the same level
- `Router.layer(router, stages)` and `Router.add_tags(router, tags)` apply only to what is written above them (see
  [Middleware](middleware.md#applying-layers))
- `Router.fallback(router, answer!)` answers when no handler can be called. It gets the reason
  (`Router.Unmatched.NotFound`, `MethodNotAllowed(methods)`, or `BadPath`), the model, and the request's metadata; the
  body is not received. For `MethodNotAllowed`, the router adds `Allow` to a `405` only if the fallback omitted it.
  Header names are compared without regard to ASCII case.
- `Router.before_routing(router, check!)` runs for every request before the route is found, so it may change the path
  that is matched (see [Middleware](middleware.md#before-routing))

A handler under a prefix reads the path as it arrived: `Extract.path` is `/api/health`, not `/health` as in axum. So the
path means the same in a layer, in a handler, and in a log, and a link built from it is right. There is no extractor for
the prefix; a router mounted in several places that needs it takes it as an argument of the function that makes the router.

A child `*` route always matches `OPTIONS *` for the whole server. Even under `/tenants/{tenant}`, it receives
no path parameters. Ordinary child paths still receive the prefix parameters before their own.

A nested router keeps its layers and its fallback. When routing fails, the router selects the fallback
with the longest matching prefix by segment count. For prefixes of equal depth, the first segment where
they differ decides the match. A static segment wins over a parameter. For example, the fallback under
`/users/me` wins over `/users/{id}` for `/users/me/missing` in either registration order.

For `NotFound`, the router runs the selected fallback's layers. For `MethodNotAllowed` and `BadPath`,
it runs the matched path's layers. In all three cases, fallback selection uses the path after
`before_routing`. If a `BeforeBody` stage then changes `head.path`, the selected fallback receives
the updated path and keeps its original scope. The fallback chooses the response status.

The right side of `merge` keeps its layers and nested fallbacks. It cannot have a root fallback
or `before_routing` checks. The left side can have both. When two merged routers share a path, a `405` for it goes to the merged router's
fallback and through neither side's layers. A router with `before_routing` checks cannot be nested inside another router.

## Testing route selection

Use `Router.probe` in a pure `expect` to check which route a method and path
select, the captured parameters, or the allowed methods. For example, the
[routing example](../../tests/guide/routing.roc) checks that its static
`/users/me` route takes precedence over `/users/{id}`:

```roc
expect Router.probe(routes, Method.GET, "/users/me") == RouteProbe.Found([])
```

Run `roc test tests/guide/routing.roc` from the repository root. These checks
run without opening a listener. To exercise extractors, middleware and handler
responses in the running application, use `zig build test-m13b`.

## Testing route responses

Use `Router.dispatch!(routes, initial, model, request)` in a test app to run a
finite request through the same router as the server. Supply the initial
middleware values, model and a `Request` with an in-memory body. Inspect the
returned response's status, headers or body. The
[response test app](../../tests/guide/route-responses.roc) checks the search
handler's text, a 400 from its query extractor, and a 401 from the private
route's middleware.

Run the checks from the test app's `init!`. Return `Err(StartupErr(message))`
on a failed assertion. From the repository root:

```sh
zig build host
roc build --opt=dev --output=route-tests tests/guide/route-responses.roc
./route-tests --check-init
```

`--check-init` runs initialization once, including any effects the app calls.
An initialization error exits with status 1. Success exits with status 0 before
the host binds a listener or starts serving traffic. These tests exercise Roc
routing and finite responses. The returned response precedes content coding
negotiation by [`Compression.layer`](files.md#compressing-responses). A handler's 200
can still become a 406 when the client rejects all available codings. Use a
listener test for that status, `Vary`, the encoded body, wire framing,
streaming and host resource limits.
