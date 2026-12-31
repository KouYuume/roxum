# Files and compression

roxum serves files from a directory you open at startup, and compresses responses with gzip on the routes you ask
for. `zig build test-files` and `zig build test-compression` check both in every backend.

A reverse proxy can do either in front of roxum (nginx's `location` with `root`, and `gzip`); see
[Deployment](deployment.md#what-the-proxy-and-roxum-each-do) for which to leave to it.

## Serving a directory

Open the directory as a root in `init!` and keep it in the model. The handle continues to serve the same directory if it is renamed.
A root that cannot be opened stops startup.

```roc
Model := { public : FileRoot }

init! = |{}| {
	public = match Files.open_root!("public") {
		Ok(root) => root
		Err(_) => return Err(StartupErr("public cannot be opened"))
	}
	Ok({ model: { public }, listen: Server.ListenOptions.{ ... } })
}
```

Serve all of it with `Files.serve`, at the route's last path parameter. The root is opened after the routes are
built, so `Files.serve` takes the function that finds it in the model:

```roc
routes = Router.new.route("/static/{*path}", MethodRouter.get(Files.serve(|model| model.public)))
```

Or reply with one file from a handler, after checking what it needs to, with `Reply.file`:

```roc
invoice = |model, context| {
	user = authorize(context)?
	Ok(Reply.file(model.invoices, "${user.id}.pdf"))
}
```

Either way:

- The `content-type` comes from the file's extension; one the reply sets with `Reply.with_headers` wins
- Nothing leads out of the root: not `..`, not an absolute path, and not a symbolic link that points outside (a
  link that stays inside works, as with Go's `os.Root`). What does is 404, as is a file that does not exist
- For a directory redirect the generated `Location` replaces any application value.
  For 206 and 416 the generated `Content-Range` likewise replaces any application value.
- A directory answers with its `index.html` when the URL path ends in `/`, and otherwise redirects (301) to the URL
  with the `/`. The redirect preserves the query string. A captured final `%2F` or `%2f` becomes `/`,
  while a static route keeps the encoded slash and appends `/`.
  A literal `%2F` in a directory name stays encoded as `%252F`. There are no directory listings
- **Everything under the root is public, dotfiles included.** A file whose name starts with `.`, such as `.env` or
  `.git/config`, is served like any other. Keeping such files out of the root is your responsibility
- Once roxum selects a file, it ignores any `ETag` and `Last-Modified` set with `Reply.with_headers` or
  `Reply.replace_headers`. The selected file (including a precompressed variant) supplies the `ETag` and,
  for file dates in years 1900 through 9999, `Last-Modified`. File replies trim spaces and tabs from both ends of the
  application's `Date` before sending it over HTTP/1 or HTTP/2. They cap `Last-Modified` at the current
  time and at any earlier valid `Date` supplied by the app.
  Responses to failed compression negotiation
  (406) and unsatisfiable ranges (416) omit both validators.
  Prefer `If-None-Match` for revalidation. A match returns 304. The field accepts a standalone `*` or a list of quoted entity tags
  across one or more field lines. A comma inside a quoted tag is part of the tag. The weak ETag includes
  the size, modification and status change times at filesystem precision, and precompressed coding.
  Same-size updates can still share a tag if the filesystem reports identical timestamps.
  All three HTTP date formats are accepted, including RFC 850 and asctime.
  Without `If-None-Match`, a single valid `If-Modified-Since` returns 304 if the file was last modified
  at or before that instant. A fractional modification time is later than the whole second shown in
  `Last-Modified`, so sending that date alone can return 200 even for an unchanged file
- The `bytes` range unit is case-insensitive. A satisfiable single byte range gets 206. A valid range starting at or beyond the file size gets 416.
  The server ignores repeated `Range` fields and any range accompanied by `If-Range`.
  Neither the weak ETag nor the whole-second date can establish that two partial responses belong to the same version.
  A malformed range (such as `bytes=5-4`), multiple ranges, or another unit gets the whole file with 200.
  A non-breaking space around the range makes it malformed
- The host reads the file in 64 KiB parts on threads of its own, so a slow disk does not hold other requests, and
  sends it with `Content-Length`. A file being sent counts as a stream in `Server.Limits.maximum_streams`

A directory redirect (301), a missing file or index (404), or an initial open failure (500) occurs before
file selection. These responses keep any validators the app supplied. The file handler adds neither
file validators nor `Vary: Accept-Encoding`, even on a root with precompressed files.

On HTTP/2, file responses use flow-controlled DATA frames. Ranges and
precompressed files work on both protocols. Dynamic gzip for a file requires HTTP/1.

### Precompressed files

Compress the files when the app is built (`app.js.br`, `app.js.gz` beside `app.js`), and open the root with them:

```roc
Files.open_root_with!("public", Files.RootOptions.{ precompressed: [Files.Precompressed.Brotli, Files.Precompressed.Gzip] })
```

roxum first opens the original file. If `app.js` is missing, a request for it returns 404 even when
`app.js.br` exists. After opening the original, roxum checks the encodings the client accepts in the
order configured on the root. In this example, a client that accepts both Brotli and gzip gets
`app.js.br` with `content-encoding: br` when both variants exist.

Once variant selection begins, the response includes `Vary: Accept-Encoding`, even if the client
gets the original file. Brotli is available only through precompressed files.

If no acceptable precompressed file is available, the server falls back to the original.
When enabled, [dynamic compression](#compressing-responses) then negotiates that file. If it has disappeared
or become a directory before it can be reopened, the server returns 404. Other reopen failures return 500.
Both reopen errors keep any app-supplied validators and include `Vary: Accept-Encoding` because
the request's accepted encodings determined whether roxum needed to reopen the file.

Only spaces and horizontal tabs around a coding name are ignored. A non-breaking space is part of the name.
Precompressed file selection and dynamic gzip use all `Accept-Encoding` field lines as one list.
For example, a request with two field values, `*` and `gzip;q=0`, excludes gzip.
Both steps preserve existing `Vary` values and add `Accept-Encoding` only if it is absent from all
`Vary` lines. This also applies when a missing precompressed file triggers a fallback to the original.

## Compressing responses

Add `Compression.layer` to the routes whose responses should be compressed:

```roc
routes =
	Router.new
		.route("/api/items", MethodRouter.get(Handler.effectful(list_items!)))
		.layer(Compression.layer(Compression.Options.{}))
```

The layer negotiates a content coding for in-memory bodies and files larger than `above_bytes`
(32 by default). It skips the size check for streams because their length is unknown when the
writer starts. It excludes responses with a `Content-Encoding` field, images other than SVG,
gRPC, gRPC-Web and server-sent events. The layer matches `image/svg+xml` and `text/event-stream` exactly,
ignoring case and parameters such as `charset=utf-8`. It excludes `application/grpc`, `application/grpc-web`
and `application/grpc-web-text`, including message format suffixes such as `+proto`.
Other media types such as `application/grpcatalog` remain eligible.

When matching the media type in `Content-Type`, the layer ignores only spaces and horizontal tabs
around the name. A trailing non-breaking space (U+00A0) is part of the name. For example, if you use
`Reply.replace_headers` to set `text/event-stream` or `application/grpc` with a trailing non-breaking
space, the response remains eligible for compression when the other conditions above are met.

Each eligible response gets
`Vary: Accept-Encoding`, even when the client declines gzip. The host compresses off the request threads.

For eligible responses, `Compression.layer` uses gzip when available and accepted. Otherwise it sends the
body uncompressed if the client allows identity. If neither option is acceptable, the layer returns an empty
406 with `Vary: Accept-Encoding`. For example, `br, identity;q=0` rules out both options, as does `*;q=0`.
The layer skips negotiation for responses that already have status 204, 205, or 304, including streams.

| Eligible response | HTTP/1 | HTTP/2 |
|---|---|---|
| Whole in-memory body | gzip or identity | gzip or identity |
| Whole stream | gzip or identity | identity only |
| Handler-supplied 206, buffered or streamed | identity only | identity only |
| File requested without `Range` | gzip or identity | identity only |
| File with any `Range` field, even if ignored | identity only | identity only |

For example, if a handler returns 206 with `Content-Range: bytes 0-63/128`, the layer sends
those 64 bytes unchanged even when the client accepts gzip. Compressing the slice would invalidate
the offsets. If the client rejects identity for an eligible 206, the layer returns an empty 406
without `Content-Range`. A handler that ignores `Range` and returns a whole in-memory body with
status 200 can still use gzip.

Dynamic gzip changes the response bytes, so the layer turns a strong `ETag` such as `"one"`
into `W/"one"`. It keeps `"one"` for identity and preserves existing weak tags. This also
applies to HEAD responses and to [trailers on buffered HTTP/2 responses](responses.md#finite-http2-trailers).
Allow two extra bytes for `W/` in the header or trailer size limit.

If your handler returns 304 itself, send the same `ETag` and `Vary` that a 200 would carry
for that request. The layer leaves a handler's 304 unchanged. For example, if you only need
weak comparison for `If-None-Match`, you can set `ETag: W/"one"` on both responses and
include `Vary: Accept-Encoding` on the 304. A weak tag cannot satisfy a tag comparison
in `If-Match`.

The layer negotiates before invoking a stream writer or evaluating file validators and ranges. For eligible files,
206, 304, 406 and 416 responses carry the same `Vary: Accept-Encoding` as the corresponding 200 response.
The 406 and 416 responses omit both file validators and preserve unrelated application headers. An accepted
[precompressed file](#precompressed-files) remains available on both protocols.

- When gzip is selected on HTTP/1, the host compresses each `Reply.stream` write and sends it immediately. Keep-alive bytes
  belong to the same gzip stream. When an HTTP/1.1 stream finishes normally or ends on drain, the
  terminal chunk follows the gzip trailer with no intervening keep-alive bytes
- On HTTP/1, a dynamically compressed file uses chunked transfer because its encoded length is unknown. A range is not
  compressed, and neither is a precompressed file again. A conditional GET or HEAD that returns 304 carries the
  same `Vary: Accept-Encoding` as the corresponding 200 response when the file is eligible for gzip
- Do not compress responses that hold a secret and text from the request in one body on TLS: their compressed length
  can tell the secret (BREACH)

The HTTP client decompresses gzip and Zstandard responses by itself; see
[Calling HTTP APIs](http-client.md#compressed-responses). `Compression.decompress_requests` is a layer for request
bodies ([Extractors](extractors.md#compressed-request-bodies)), and `Compression.decompress!` is there for other bodies.
