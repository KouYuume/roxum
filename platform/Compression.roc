import ContentCoding
import HeaderValue
import HostCompress
import Http
import HttpError
import MediaSyntax
import Middleware
import Reply

## Compressing response bodies with gzip. Apply the layer to the
## routes whose responses should be compressed, with `Router.layer` or
## `MethodRouter.layer`:
##
## ```roc
## routes = Router.new.route(...).layer(Compression.layer(Compression.Options.{}))
## ```
##
## The layer negotiates a content coding for in-memory bodies and files
## larger than `above_bytes`. Streams skip the size check. The layer skips
## negotiation for statuses 204, 205, and 304, responses with a
## `Content-Encoding` field, images other than SVG, gRPC, gRPC-Web and server-sent
## events. Eligible responses get `Vary: Accept-Encoding`.
##
## When the client accepts gzip, both protocols can compress whole bodies
## in memory. HTTP/1 can also compress whole streams and files. Any
## `Range` request field disables dynamic gzip for files.
## An eligible 206 can only use identity because the byte ranges have
## already been selected. If no available coding is acceptable, the layer
## returns an empty 406 without `Content-Range` before starting a writer.
## Dynamic gzip weakens a strong ETag in the headers or trailers. Weak
## ETags and tags on responses the layer leaves uncompressed are unchanged.
## The host compresses off the request threads.
##
## Do not compress responses that put a secret and text from the request
## in one body, on TLS: their compressed length can tell the secret
## (BREACH).
Compression := [].{

	## In-memory bodies and files at or below `above_bytes` (32 by default)
	## skip negotiation.
	Options := {
		above_bytes : U64 ?? 32,
	}

	layer : Compression.Options -> List(Middleware.Stage(model, tag, provided))
	layer = |options| {
		marked = { above_bytes: options.above_bytes }
		[Middleware.Stage.AfterHandler(|_model, _head, reply| Reply.compressible(reply, marked))]
	}

	## A content coding `decompress!` reads.
	Coding := [Gzip, Zstd]

	## Decompresses `bytes`, such as a response body an outside API sent
	## with `content-encoding: gzip`. A body that would be larger
	## than `maximum_bytes` is `DecompressedTooLarge` as soon as it passes
	## the limit, so a small body that expands to gigabytes takes no more
	## memory than that. The host decompresses off the request threads.
	decompress! : List(U8), Compression.Coding, U64 => Try(List(U8), [DecompressedTooLarge, DecompressFailed])
	decompress! = |bytes, coding, maximum_bytes| {
		code = match coding {
			Compression.Coding.Gzip => 0
			Compression.Coding.Zstd => 1
		}
		match HostCompress.decompress!(bytes, code, maximum_bytes) {
			HostCompress.Decompressed.Decompressed(decompressed) => Ok(decompressed)
			HostCompress.Decompressed.TooLarge => Err(DecompressedTooLarge)
			HostCompress.Decompressed.Invalid => Err(DecompressFailed)
		}
	}

	## A layer that decompresses a request body sent with `Content-Encoding: gzip`
	## or `zstd` before the handler reads it. A body with no
	## `Content-Encoding`, or `identity`, passes through. Answers 415 for another
	## coding during `BeforeBody`, 413 when the body would decompress to
	## more than `maximum_bytes`, and 400 when it is not valid in its coding. A
	## `Handler.streaming` handler gets the parts as they were sent.
	decompress_requests : U64 -> List(Middleware.Stage(model, tag, provided))
	decompress_requests = |maximum_bytes| [
		Middleware.Stage.BeforeBody(
			|_model, head|
				match request_coding(head.headers) {
					Ok(_) => Ok(head)
					Err(Unsupported) => Err(Reply.error(HttpError.{ status: 415, message: "unsupported Content-Encoding" }))
				},
		),
		Middleware.Stage.AfterBody(
			|_model, head, body|
				match request_coding(head.headers) {
					Err(Unsupported) | Ok(None) => Ok(body)
					Ok(Some(coding)) =>
						match Compression.decompress!(body, coding, maximum_bytes) {
							Ok(decompressed) => Ok(decompressed)
							Err(DecompressedTooLarge) => Err(Reply.error(HttpError.{ status: 413, message: "request body too large" }))
							Err(DecompressFailed) => Err(Reply.error(HttpError.bad_request("request body is not valid in its Content-Encoding")))
						},
				},
		),
	]

	## Compresses `response` for `request` when it should be. Platform code
	## only.
	respond! : Http.Request, { above_bytes : U64 }, Http.Response => Http.Response
	respond! = |request, options, response|
		match response.body {
			Http.ResponseBody.Bytes(bytes) =>
				if !Compression.eligible(response.status, response.headers, List.len(bytes), options.above_bytes) {
					response
				} else {
					accepted = ContentCoding.field_value(request.headers)
					match choose_coding(accepted, response.status, Bool.True) {
						NotAcceptable => Compression.not_acceptable(response)
						Identity => { ..response, headers: ContentCoding.vary_on_accept_encoding(response.headers) }
						Gzip => encoded_response(response, accepted, HostCompress.gzip!(bytes))
					}
				}
			Http.ResponseBody.Empty => response
		}

	## The head of a body sent as it goes, written or a file: with
	## `content-encoding: gzip` and `gzip: Bool.True` when the host is to
	## compress it. HTTP/2 writers cannot apply dynamic gzip. Reject an
	## unacceptable fallback before starting the writer. Platform code only.
	plan : Http.Request, { above_bytes : U64 }, Http.Response, [Stream, File({ size : U64, range_requested : Bool })] -> Try({ headers : List(Http.ResponseHeader), gzip : Bool, negotiated : Bool }, [NotAcceptable])
	plan = |request, options, response, source| {
		(eligible_for_negotiation, range_requested) = match source {
			File(file) => (Compression.eligible(response.status, response.headers, file.size, options.above_bytes), file.range_requested)
			Stream => (Compression.eligible_type(response.status, response.headers), Bool.False)
		}
		if !eligible_for_negotiation {
			return Ok({ headers: response.headers, gzip: Bool.False, negotiated: Bool.False })
		}
		can_gzip = request.version != Http.Version.Http20 and !range_requested
		accepted = ContentCoding.field_value(request.headers)
		coding = choose_coding(accepted, response.status, can_gzip)
		if coding == NotAcceptable {
			return Err(NotAcceptable)
		}
		varied = ContentCoding.vary_on_accept_encoding(response.headers)
		if coding == Gzip {
			Ok({ headers: gzip_headers(varied), gzip: Bool.True, negotiated: Bool.True })
		} else {
			Ok({ headers: varied, gzip: Bool.False, negotiated: Bool.True })
		}
	}

	## A 406 carries no bytes from the requested range.
	not_acceptable : Http.Response -> Http.Response
	not_acceptable = |response| {
		headers = List.drop_if(response.headers, |header| Http.HeaderName.inner(header.name).caseless_ascii_equals("content-range"))
		{ ..response, status: 406, headers: ContentCoding.vary_on_accept_encoding(headers), trailers: [], body: Http.ResponseBody.Empty }
	}

	## Whether to negotiate a coding for a body of known length.
	eligible : U16, List(Http.ResponseHeader), U64, U64 -> Bool
	eligible = |status, headers, length, above_bytes| length > above_bytes and Compression.eligible_type(status, headers)

	## Whether to negotiate a coding regardless of length.
	eligible_type : U16, List(Http.ResponseHeader) -> Bool
	eligible_type = |status, headers|
		if ContentCoding.status_forbids_body(status) or has_header(headers, "content-encoding") {
			Bool.False
		} else {
			content_type = match List.find_first(headers, |header| Http.HeaderName.inner(header.name).caseless_ascii_equals("content-type")) {
				Ok(header) => HeaderValue.inner(header.value)
				Err(_) => ""
			}
			name = match Str.split_first(content_type, ";") {
				Ok({ before, after: _ }) => before
				Err(_) => content_type
			}
			media = MediaSyntax.trim_ows(name.to_utf8()).with_ascii_lowercased()
			image = Str.starts_with(media, "image/") and media != "image/svg+xml"
			# gRPC and gRPC-Web can have a message format suffix such as +proto.
			base = match Str.split_first(media, "+") {
				Ok({ before, after: _ }) => before
				Err(_) => media
			}
			grpc = base == "application/grpc" or base == "application/grpc-web" or base == "application/grpc-web-text"
			!(image or grpc or media == "text/event-stream")
		}
}

# Byte offsets refer to the encoded representation. Compressing a slice
# after range selection would invalidate them (RFC 9110 §14.1.2).
choose_coding : Str, U16, Bool -> [Gzip, Identity, NotAcceptable]
choose_coding = |accepted, status, can_gzip|
	if status != 206 and can_gzip and ContentCoding.accepts(accepted, "gzip") {
		Gzip
	} else if ContentCoding.accepts(accepted, "identity") {
		Identity
	} else {
		NotAcceptable
	}

# The host signals compression failure with an empty list.
encoded_response : Http.Response, Str, List(U8) -> Http.Response
encoded_response = |response, accepted, compressed| {
	if List.is_empty(compressed) and !ContentCoding.accepts(accepted, "identity") {
		return Compression.not_acceptable(response)
	}
	varied = ContentCoding.vary_on_accept_encoding(response.headers)
	if List.is_empty(compressed) {
		{ ..response, headers: varied }
	} else {
		{
			..response,
			headers: gzip_headers(varied),
			trailers: List.map(response.trailers, weaken_etag),
			body: Http.ResponseBody.Bytes(compressed),
		}
	}
}

gzip_headers : List(Http.ResponseHeader) -> List(Http.ResponseHeader)
gzip_headers = |headers|
	List.append(List.map(headers, weaken_etag), Http.ResponseHeader.{ name: Http.HeaderName.("content-encoding"), value: "gzip" })

# Gzip changes representation bytes (RFC 9110 §8.8.3.3). Only a strong
# tag starts with a quote after any HTTP/1 field whitespace.
weaken_etag : Http.ResponseHeader -> Http.ResponseHeader
weaken_etag = |field| {
	if !Http.HeaderName.inner(field.name).caseless_ascii_equals("etag") {
		return field
	}
	match Str.split_first(HeaderValue.inner(field.value), "\"") {
		Ok({ before, after }) if List.all(before.to_utf8(), |b| b == ' ' or b == '\t') => {
			value = HeaderValue.from_str("${before}W/\"${after}") ?? field.value
			{ ..field, value }
		}
		_ => field
	}
}

has_header : List(Http.ResponseHeader), Str -> Bool
has_header = |headers, name| List.any(headers, |header| Http.HeaderName.inner(header.name).caseless_ascii_equals(name))

## The coding a request body arrived in. More than one is not supported.
request_coding = |headers|
	match List.keep_if(headers, |header| header.name == Http.HeaderName.("content-encoding")) {
		[] => Ok(None)
		[header] =>
			match MediaSyntax.trim_ows(header.value).with_ascii_lowercased() {
				"identity" => Ok(None)
				"gzip" | "x-gzip" => Ok(Some(Compression.Coding.Gzip))
				"zstd" => Ok(Some(Compression.Coding.Zstd))
				_ => Err(Unsupported)
			}
		_ => Err(Unsupported)
	}

expect Compression.eligible_type(200, [Http.ResponseHeader.{ name: Http.HeaderName.("content-type"), value: "text/event-stream\u(A0)" }])
expect Compression.eligible(200, [], 33, 32)
expect !Compression.eligible(200, [], 32, 32)
expect !Compression.eligible_type(204, [])
expect !Compression.eligible_type(205, [])
expect Compression.eligible_type(206, [])
expect choose_coding("gzip", 206, Bool.True) == Identity
expect choose_coding("gzip, identity;q=0", 206, Bool.True) == NotAcceptable
expect choose_coding("gzip", 207, Bool.True) == Gzip
expect !Compression.eligible(304, [], 1000, 32)
expect !Compression.eligible(200, [Http.ResponseHeader.{ name: Http.HeaderName.("Content-Encoding"), value: "br" }], 1000, 32)
expect !Compression.eligible(200, [Http.ResponseHeader.{ name: Http.HeaderName.("content-type"), value: "image/png" }], 1000, 32)
expect !Compression.eligible_type(200, [Http.ResponseHeader.{ name: Http.HeaderName.("Content-Type"), value: "ImAgE/PNG" }])
expect Compression.eligible(200, [Http.ResponseHeader.{ name: Http.HeaderName.("content-type"), value: "image/svg+xml" }], 1000, 32)
expect !Compression.eligible(200, [Http.ResponseHeader.{ name: Http.HeaderName.("content-type"), value: "text/event-stream" }], 1000, 32)
expect Compression.eligible_type(200, [Http.ResponseHeader.{ name: Http.HeaderName.("content-type"), value: "Image/SVG+XML ; charset=utf-8" }])
expect !Compression.eligible_type(200, [Http.ResponseHeader.{ name: Http.HeaderName.("content-type"), value: "image/svg+xml-extra" }])
expect !Compression.eligible_type(200, [Http.ResponseHeader.{ name: Http.HeaderName.("content-type"), value: "Text/Event-Stream; charset=utf-8" }])
expect Compression.eligible_type(200, [Http.ResponseHeader.{ name: Http.HeaderName.("content-type"), value: "text/event-stream-x" }])
expect !Compression.eligible_type(200, [Http.ResponseHeader.{ name: Http.HeaderName.("content-type"), value: "application/grpc" }])
expect !Compression.eligible_type(200, [Http.ResponseHeader.{ name: Http.HeaderName.("content-type"), value: "Application/GRPC+proto; charset=utf-8" }])
expect !Compression.eligible_type(200, [Http.ResponseHeader.{ name: Http.HeaderName.("content-type"), value: "application/grpc-web+proto" }])
expect !Compression.eligible_type(200, [Http.ResponseHeader.{ name: Http.HeaderName.("content-type"), value: "application/grpc-web-text" }])
expect Compression.eligible_type(200, [Http.ResponseHeader.{ name: Http.HeaderName.("content-type"), value: "application/grpcatalog" }])
expect Compression.eligible_type(200, [Http.ResponseHeader.{ name: Http.HeaderName.("content-type"), value: "application/grpc-web-extra+proto" }])
expect Compression.eligible(200, [Http.ResponseHeader.{ name: Http.HeaderName.("content-type"), value: "application/json" }], 1000, 32)

# Vary must include negotiation for both encoded and identity responses,
# with no prior field, an unrelated field, or an existing encoding field.
expect {
	List.all(
		["gzip", "gzip;q=0"],
		|accepted| {
			request = Http.Request.{
				method: Http.Method.GET,
				version: Http.Version.Http11,
				raw_target: "/".to_utf8(),
				path: "/",
				query: [],
				headers: [Http.RequestHeader.{ name: Http.HeaderName.("accept-encoding"), value: accepted.to_utf8() }],
				body: Http.RequestBody.Empty,
				remote_addr: Http.RemoteAddr.Tcp({ ip: Http.IpAddr.V4((127, 0, 0, 1)), port: 1 }),
				request_id: "test",
			}
			List.all(
				[[], [Http.ResponseHeader.{ name: Http.HeaderName.("Vary"), value: "Origin" }], [Http.ResponseHeader.{ name: Http.HeaderName.("vary"), value: "accept-encoding" }]],
				|headers| {
					List.all(
						[File({ size: 33, range_requested: Bool.False }), Stream],
						|source| {
							planned = match Compression.plan(request, { above_bytes: 32 }, { status: 200, headers, body: Http.ResponseBody.Empty }, source) {
								Ok(plan) => plan
								Err(NotAcceptable) => return Bool.False
							}
							vary = List.keep_if(planned.headers, |header| Http.HeaderName.inner(header.name).caseless_ascii_equals("vary"))
							planned.gzip == (accepted == "gzip")
								and List.all(headers, |header| List.contains(planned.headers, header))
								and List.len(List.keep_if(vary, |header| HeaderValue.inner(header.value) == "accept-encoding")) == 1
						},
					)
				},
			)
		},
	)
}

# Preserve the opaque value, field whitespace and unrelated quoted fields.
expect {
	empty = Http.ResponseHeader.{ name: Http.HeaderName.("eTaG"), value: "\"\"" }
	padded = { ..empty, value: " \t\"a,b\" " }
	weak = { ..empty, value: "W/\"one\"" }
	other = Http.ResponseHeader.{ name: Http.HeaderName.("x-etag"), value: "\"one\"" }
	weaken_etag(empty) == { ..empty, value: "W/\"\"" }
		and weaken_etag(padded) == { ..padded, value: " \tW/\"a,b\" " }
		and weaken_etag(weak) == weak
		and weaken_etag(other) == other
}

# A failed compressor may fall back only to an acceptable representation.
expect {
	tag = Http.ResponseHeader.{ name: Http.HeaderName.("etag"), value: "\"one\"" }
	response = Http.Response.{ status: 200, headers: [tag], body: Http.ResponseBody.Bytes([1]), trailers: [Http.ResponseHeader.{ name: Http.HeaderName.("x-end"), value: "ok" }] }
	fallback = encoded_response(response, "gzip", [])
	refused = encoded_response(response, "gzip, identity;q=0", [])
	match (fallback.body, refused.body) {
		(Http.ResponseBody.Bytes([1]), Http.ResponseBody.Empty) =>
			fallback.status == 200 and fallback.trailers == response.trailers
				and List.contains(fallback.headers, tag)
				and refused.status == 406 and List.is_empty(refused.trailers)
		_ => Bool.False
	}
}
