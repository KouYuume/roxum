# Responses

A handler returns a `Reply`. `Reply.text`, `Reply.json`, and `Reply.status` cover the plain cases; `Reply.with_status` and
`Reply.with_headers` / `Reply.replace_headers` change any reply. A body written as it goes is
[`Reply.stream`](streaming.md#writing-a-body), and a file is [`Reply.file`](files.md#serving-a-directory).

## Finite HTTP/2 trailers

`Reply.with_trailers` appends final fields after a finite response body. Repeated
calls append in order; changing ordinary headers does not replace trailers.
`Response.trailers` is also available on `Reply.full` and defaults to `[]`.

```roc
Reply.text("result").with_trailers([
    ResponseHeader.{ name: HeaderName.("x-result"), value: "complete" },
])
```

Use an HTTP/2 listener. The host checks trailers on the final buffered response
after [compression negotiation](files.md#compressing-responses). If the client
rejects all available encodings for an eligible response, `Compression.layer`
replaces it with an empty 406 without trailers. This also applies to HEAD requests.

When the final response has nonempty trailers, HTTP/1 reports an encoding error
and returns 500. On HTTP/2, invalid fields, HEAD requests, and statuses 204, 205,
and 304 reset the stream before a successful response is sent. An empty list
keeps ordinary behavior.

Trailers on `Reply.stream` or `Reply.file` fail the handler before the writer or
file operation runs.

Names are normalized to lowercase. Final fields have a separate 64-field and
16 KiB budget, counting name bytes, value bytes, and 32 bytes per field. The host
checks the final size after [dynamic gzip](files.md#compressing-responses) adds
two bytes to a strong `ETag`. Exceeding the budget resets the stream. The host
rejects pseudo-fields, connection-specific fields, framing fields, `host`,
`trailer`, `content-type`, `content-encoding`, `content-range`, and authentication
fields. Values must satisfy HTTP field syntax and cannot have leading/trailing whitespace.
The host transports metadata such as `grpc-status` without interpreting it;
this API alone does not implement gRPC.

## JSON

`Reply.json` encodes a value, as axum's `Json` does. A record or a list encodes as it is, and a nominal type opts in with
`encoder_for : _`. The result is always valid JSON, whatever the strings in the value contain.

```roc
Item := { name : Str, count : U64 }.{
	encoder_for : _
}

Reply.json(Item.{ name: "roxum", count: 1 })                  # {"count":1,"name":"roxum"}
Reply.json({ error: "invalid_item" }).with_status(400)
```

A `Str` becomes a JSON string: `Reply.json("ok")` sends `"ok"`. JSON that is already encoded, such as text from a
database, goes through `Reply.bytes(text.to_utf8(), "application/json")`, which sends it as it is.

An `F32` or `F64` does not compile here, because it may be `NaN` or an infinity, which JSON cannot represent. Use `Dec`, or
encode it with `Json.to_str_try` and decide what a failure answers.

## Bytes

`Reply.bytes` takes the media type, so a browser never has to guess one from the content. A string literal is checked at
compile time; a value computed at run time goes through `MediaType.from_str`. Both forms reject carriage returns and
line feeds anywhere in the media type. A space or horizontal tab may appear inside a quoted value or
around a semicolon, but the field cannot end with either byte. Each parameter needs a token name and a token
or double-quoted value, with no spaces around `=`. Quote values containing spaces or semicolons. Inside quotes, escape a
double quote or backslash with a backslash. An empty quoted value such as `p=""` is valid. Outside quotes,
roxum requires a parameter after each semicolon, so it rejects trailing or consecutive semicolons.
Invalid computed values return `Err(InvalidMediaType)`.

```roc
Reply.bytes(pdf, "application/pdf")
Reply.bytes(csv, "text/csv; profile=\"a;b\"; charset=utf-8")
Reply.bytes(data, "application/octet-stream")   # bytes of no known type
```

## HTML

Return rendered HTML with its media type. Escape request data for the context
where the renderer inserts it. See [build-time pages](static-pages.md) for static content.

```roc
Reply.bytes(page.to_utf8(), "text/html; charset=utf-8")
```

## Redirects

The name says what the client does next. Each returns `Err(InvalidLocation)` for a value with a control byte. It does not
check where the location goes: a destination that came from a request needs the app's own check, or it is an open redirect.

| Function | Status | The client |
|---|---|---|
| `Redirect.see_other(location)` | 303 | fetches the location with GET, as after a form's POST |
| `Redirect.temporary(location)` | 307 | repeats the same method and body at the location, this time |
| `Redirect.permanent(location)` | 308 | repeats the same method and body there, from now on |

## Downloads

`Reply.attachment(reply, filename)` adds `Content-Disposition` to any reply, plain, streamed, or a file, so a browser saves
it. A name beyond ASCII is sent as RFC 8187 `filename*`, with a plain fallback. It returns `Err(InvalidFilename)` for an
empty name, `.`, `..`, or one with `/`, `\`, or a control byte.

## JSON Lines

`Reply.json_lines` writes one JSON value per line as it goes, for a long export that should not sit in memory. Each value
is encoded as JSON; the helper adds the newline and `Content-Type: application/x-ndjson`.

```roc
Reply.json_lines(|lines| {
	for order in orders {
		JsonLines.write!(lines, order)?
	}
	Ok({})
})
```

## Links to a route

`Path` keeps a route's pattern in one place, for registering it and for building links, so changing the route cannot leave
a link behind. Values are percent-encoded.

```roc
article = Path.new("/articles/{id}")

Router.route(router, Path.pattern(article), MethodRouter.get(show))

Path.url(article, { id: id })   # Ok("/articles/42"), for an id of 42
```

The record's fields hold a `Str`, an integer, a `Dec`, or a `Bool`. Write the name out for a single field: in Roc, `{ id }`
is a block whose value is `id`, not a record, and `Path.url` answers `Err(UnknownParam(""))`. A name is not checked against the pattern at compile
time. `Path.url` returns `Err(MissingParam(name))` or `Err(UnknownParam(name))` for a missing or extra field.
Pass a flat record. For example, `Path.url(article, { id: "42", author: { id: "7" } })` returns
`Err(UnknownParam("author"))`. A nested value for a declared parameter, such as `{ id: { id: "7" } }`,
returns `Err(InvalidValue("id"))`.

`Path.new` checks slash-prefixed patterns using the [routing rules](routing.md). Parameter names must be
unique and a catch-all must come last. For links, `Path.new` also rejects consecutive slashes anywhere
in the pattern because the HTTP host rejects those paths. A single trailing slash is valid.

`Path.pattern` keeps the original spelling for registration. In static segments, `Path.url` encodes
characters such as `?`, `#`, spaces, and non-ASCII text. It keeps existing escapes, including their hex
letter case. Pass string parameters as unencoded text.

```roc
doc = Path.new("/docs/a?b/{id}")
Path.url(doc, { id: 42.U64 })   # Ok("/docs/a%3Fb/42")
```

URL resolution removes whole segments such as `%2e` or `.%2E`. `Path.new` rejects static segments
that decode to `.` or `..`. To link to the literal text `%2e`, write `%252e`.

In a static segment, write a literal percent sign as `%25`. `Path.new` rejects incomplete or malformed escapes.
If a segment decodes to invalid UTF-8, the router matches its original spelling, so the segment must
already be valid in an HTTP path. For example, `/%FF%3F` is valid and `/%FF?` is rejected.

Both kinds of parameter reject empty values, NUL, leading or
repeated slashes, and `.` or `..` segments with `Err(InvalidValue(name))`. A single trailing slash is valid.
For example, `a/b/` becomes `a%2Fb%2F` in `{id}` and stays `a/b/` in `{*rest}` whereas `a//b` fails in both.

## Cookies

The optional [`roxum-cookie`](../../integrations/roxum-cookie/README.md) package sets, removes, and signs cookies.
`Cookie.add` returns `Err` for a cookie a browser would drop, such as `SameSite=None` without `secure`.

```roc
Reply.text("ok") |> Cookie.add(Cookie.{ name: "theme", value: "dark" })
```
