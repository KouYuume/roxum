import Handler
import HostBody
import Http
import HttpError
import Middleware
import Reply
import ResponseWriter
import RequestHead
import RouteContext

## Runs a handler and the layers around it. `layers` lists them
## outermost first, as written; each layer is a list of `Middleware.Stage`s
## that share its position. A reply made at position `i`
## (a stage of layer `i` that rejects, or `List.len(layers)` for the handler
## and the body read) goes out through the `AfterHandler` layers of the layers
## before `i`, innermost first.
Pipeline :: [].{
	## Runs the `BeforeBody` layers in order. `Err` holds the position
	## of the stage that answered, the metadata it saw, and its reply.
	before! : List(List(Middleware.Stage(model, tag, provided))), model, RequestHead(tag, provided) => Try(RequestHead(tag, provided), { at : U64, head : RequestHead(tag, provided), reply : Reply })
	before! = |layers, model, head| {
		var $head = head
		var $index = 0
		while $index < List.len(layers) {
			for stage in list_get(layers, $index) {
				match stage {
					Middleware.Stage.BeforeBody(check!) =>
						match check!(model, $head) {
							Ok(next) => { $head = next }
							Err(reply) => return Err({ at: $index, head: $head, reply })
						}
					Middleware.Stage.OnChunk(_) | Middleware.Stage.AfterBody(_) | Middleware.Stage.AfterHandler(_) => {}
				}
			}
			$index = $index + 1
		}
		Ok($head)
	}

	## Passes `reply`, made at position `at`, out through the `AfterHandler`
	## layers before `at`.
	after! : List(List(Middleware.Stage(model, tag, provided))), U64, model, RequestHead(tag, provided), Reply => Reply
	after! = |layers, at, model, head, reply| {
		var $reply = reply
		var $index = at
		while $index > 0 {
			$index = $index - 1
			layer = list_get(layers, $index)
			var $stage_index = List.len(layer)
			while $stage_index > 0 {
				$stage_index = $stage_index - 1
				match list_get(layer, $stage_index) {
					Middleware.Stage.AfterHandler(change!) => { $reply = change!(model, head, $reply) }
					Middleware.Stage.BeforeBody(_) | Middleware.Stage.OnChunk(_) | Middleware.Stage.AfterBody(_) => {}
				}
			}
		}
		$reply
	}

	## Runs the `BeforeBody` stages of `layers`, then `make!` with the metadata
	## they returned, without receiving the body (a fallback, a 405, or a bad path
	## parameter), and sends the reply out through the `AfterHandler` stages.
	## `made` says whether `make!` made the reply, rather than a stage that
	## stopped before it.
	without_body! : List(List(Middleware.Stage(model, tag, provided))), model, RequestHead(tag, provided), (RequestHead(tag, provided) => Reply) => { reply : Reply, made : Bool }
	without_body! = |layers, model, head, make!|
		match Pipeline.before!(layers, model, head) {
			Err(stopped) => { reply: Pipeline.after!(layers, stopped.at, model, stopped.head, stopped.reply), made: Bool.False }
			Ok(ready) => { reply: Pipeline.after!(layers, List.len(layers), model, ready, make!(ready)), made: Bool.True }
		}

	## A reply from a matched endpoint belongs to its route even when a
	## middleware stage stops the request before the handler runs.
	run! : List(List(Middleware.Stage(model, tag, provided))), Handler(model, tag, provided), model, RequestHead(tag, provided), Http.Request => Reply
	run! = |layers, handler, model, head, request|
		match Pipeline.before!(layers, model, head) {
			Err(stopped) => Pipeline.after!(layers, stopped.at, model, stopped.head, stopped.reply)
			Ok(ready) => {
				# Without a `BeforeBody` stage, `ready` is `head`, whose metadata
				# `request` already carries; copying it back would change nothing.
				updated = if has_before_body(layers) {
					RequestHead.apply(ready, request)
				} else {
					request
				}
				made = match Handler.duplex_start(handler) {
					Ok(begin!) => duplex!(layers, begin!, model, ready, updated)
					Err(NotDuplex) =>
						match Handler.streaming_start(handler) {
							Ok(begin!) => stream!(layers, begin!, model, ready, updated)
							Err(NotStreaming) => whole!(layers, handler, model, ready, updated)
						}
				}
				Pipeline.after!(layers, made.at, model, ready, made.reply)
			}
		}
}

has_before_body = |layers| {
	for layer in layers {
		for stage in layer {
			match stage {
				Middleware.Stage.BeforeBody(_) => return Bool.True
				Middleware.Stage.OnChunk(_) | Middleware.Stage.AfterBody(_) | Middleware.Stage.AfterHandler(_) => {}
			}
		}
	}
	Bool.False
}

## Receives the whole body, passes it through the `OnChunk` and `AfterBody`
## layers, and calls the handler with it.
whole! = |layers, handler, model, head, request| {
	end = List.len(layers)
	received = match request.body {
		Http.RequestBody.Stream(stream) => {
			match head.whole_body_limit {
				Bytes(bytes) => stream.limit_whole!(bytes)
				ServerDefault => {}
			}
			read_parts!(layers, |maximum| stream.read_whole!(maximum))
		}
		Http.RequestBody.Bytes(bytes) =>
			match within_limit(bytes, head.whole_body_limit) {
				Ok({}) => pass_parts(layers, bytes)
				Err(reply) => Err({ at: end, reply })
			}
		Http.RequestBody.Empty => pass_parts(layers, [])
	}
	match received {
		Err(stopped) => stopped
		Ok(body) =>
			match after_body!(layers, model, head, body) {
				Err(stopped) => stopped
				Ok(checked) => {
					context = RouteContext.{ request: { ..request, body: Http.RequestBody.Bytes(checked) }, path_params: head.path_params, provided: head.provided }
					reply = match Handler.run!(handler, model, context) {
						Ok(value) | Err(value) => value
					}
					{ at: end, reply }
				}
			}
	}
}

## Feeds the body to a streaming handler part by part, through the `OnChunk`
## layers.
stream! = |layers, begin!, model, head, request| {
	end = List.len(layers)
	match begin!(model, head) {
		Err(reply) => { at: end, reply }
		Ok(started) =>
			match request.body {
				Http.RequestBody.Stream(stream) => {
					match head.streamed_body_limit {
						Bytes(bytes) => stream.limit_streamed!(bytes)
						Unlimited => stream.limit_streamed!(18_446_744_073_709_551_615)
						ServerDefault => {}
					}
					feed_stream!(layers, checks_of(layers), started, stream)
				}
				Http.RequestBody.Bytes(bytes) =>
					match within_streamed_limit(bytes, head.streamed_body_limit) {
						Ok({}) => feed_bytes!(layers, checks_of(layers), started, bytes)
						Err(reply) => {
							started.abort!(Handler.StreamEnd.TooLarge)
							{ at: end, reply }
						}
					}
				Http.RequestBody.Empty => feed_bytes!(layers, checks_of(layers), started, [])
			}
	}
}

# A forwarding callback can decorate the rejection. Remove the marker
# before response middleware sees it, retaining the wrapper order.
aborted_reply : Reply -> Try(Reply, [NeedsAbort])
aborted_reply = |reply|
	match reply {
		ChunkAborted(inner) => Ok(inner)
		WithStatus(status, inner) => Ok(Reply.WithStatus(status, aborted_reply(inner)?))
		WithHeaders(headers, inner) => Ok(Reply.WithHeaders(headers, aborted_reply(inner)?))
		WithTrailers(trailers, inner) => Ok(Reply.WithTrailers(trailers, aborted_reply(inner)?))
		ReplaceHeaders(headers, inner) => Ok(Reply.ReplaceHeaders(headers, aborted_reply(inner)?))
		Compressible(options, inner) => Ok(Reply.Compressible(options, aborted_reply(inner)?))
		_ => Err(NeedsAbort)
	}

expect aborted_reply(Reply.text("x").with_status(422)).is_err()
expect aborted_reply(Reply.ChunkAborted(Reply.text("x")).with_status(422)).map_ok(Reply.status_code) == Ok(422)

feed_part! = |layers, checks, sink, bytes| {
	passed = match pass_checks(checks, bytes) {
		Err(stopped) => {
			sink.abort!(Handler.StreamEnd.Rejected)
			return Err(stopped)
		}
		Ok(value) => value
	}
	match sink.chunk!(passed.bytes) {
		Err(reply) =>
			match aborted_reply(reply) {
				Ok(cleaned) => {
					sink.abort!(Handler.StreamEnd.MultipartRejected)
					Err({ at: List.len(layers), reply: cleaned })
				}
				Err(NeedsAbort) => {
					sink.abort!(Handler.StreamEnd.Rejected)
					Err({ at: List.len(layers), reply })
				}
			}
		Ok(next) => Ok({ checks: passed.checks, sink: next })
	}
}

feed_stream! = |layers, checks, sink, stream|
	match stream.read!(part_bytes) {
		HostBody.RequestRead.Chunk(bytes) =>
			match feed_part!(layers, checks, sink, bytes) {
				Err(stopped) => stopped
				Ok(next) => feed_stream!(layers, next.checks, next.sink, stream)
			}
		HostBody.RequestRead.End => finish_stream!(layers, checks, sink)
		other => {
			failure = read_failure(other)
			sink.abort!(failure.end)
			{ at: List.len(layers), reply: failure.reply }
		}
	}

feed_bytes! = |layers, checks, sink, bytes|
	if List.is_empty(bytes) {
		finish_stream!(layers, checks, sink)
	} else {
		part = List.take_first(bytes, part_bytes)
		match feed_part!(layers, checks, sink, part) {
			Err(stopped) => stopped
			Ok(next) => feed_bytes!(layers, next.checks, next.sink, List.drop_first(bytes, List.len(part)))
		}
	}

finish_stream! = |layers, checks, sink|
	match finish_checks(checks) {
		Err(stopped) => {
			sink.abort!(Handler.StreamEnd.Rejected)
			stopped
		}
		Ok({}) => {
			reply = match sink.done!() {
				Ok(value) | Err(value) => value
			}
			{ at: List.len(layers), reply }
		}
	}

## Reads a whole body part by part through the `OnChunk` layers. With none,
## it asks for all of it at once, which the host answers in one part when the
## body has already arrived.
read_parts! = |layers, read!| {
	checks = checks_of(layers)
	maximum = if List.is_empty(checks) { whole_read_bytes } else { part_bytes }
	read_parts_help!(layers, checks, read!, maximum, [])
}

read_parts_help! = |layers, checks, read!, maximum, received|
	match read!(maximum) {
		HostBody.RequestRead.Chunk(bytes) =>
			match pass_checks(checks, bytes) {
				Err(stopped) => Err(stopped)
				Ok(passed) => read_parts_help!(layers, passed.checks, read!, maximum, List.concat(received, passed.bytes))
			}
		HostBody.RequestRead.End =>
			match finish_checks(checks) {
				Err(stopped) => Err(stopped)
				Ok({}) => Ok(received)
			}
		other => Err({ at: List.len(layers), reply: (read_failure(other)).reply })
	}

## Passes a body built in Roc code through the `OnChunk` layers, in parts the
## size the host reads.
pass_parts = |layers, bytes| {
	checks = checks_of(layers)
	# With no chunk checks, splitting and rebuilding an already received body
	# cannot change its bytes or reject it. Keep the original list instead.
	if List.is_empty(checks) { Ok(bytes) }
	else { pass_parts_help(checks, bytes, []) }
}

pass_parts_help = |checks, bytes, received|
	if List.is_empty(bytes) {
		match finish_checks(checks) {
			Err(stopped) => Err(stopped)
			Ok({}) => Ok(received)
		}
	} else {
		part = List.take_first(bytes, part_bytes)
		match pass_checks(checks, part) {
			Err(stopped) => Err(stopped)
			Ok(passed) => pass_parts_help(passed.checks, List.drop_first(bytes, List.len(part)), List.concat(received, passed.bytes))
		}
	}

## The `OnChunk` layers with their layers' positions, outermost first.
checks_of = |layers| {
	var $checks = []
	var $index = 0
	for layer in layers {
		for stage in layer {
			match stage {
				Middleware.Stage.OnChunk(check) => { $checks = List.append($checks, { at: $index, check }) }
				Middleware.Stage.BeforeBody(_) | Middleware.Stage.AfterBody(_) | Middleware.Stage.AfterHandler(_) => {}
			}
		}
		$index = $index + 1
	}
	$checks
}

## Passes one part through every check in order, each seeing the bytes the
## one before it passed on.
pass_checks = |checks, bytes| {
	var $bytes = bytes
	var $next = []
	for entry in checks {
		match Middleware.ChunkCheck.step(entry.check, $bytes) {
			Err(reply) => return Err({ at: entry.at, reply })
			Ok(stepped) => {
				$bytes = stepped.bytes
				$next = List.append($next, { at: entry.at, check: stepped.next })
			}
		}
	}
	Ok({ checks: $next, bytes: $bytes })
}

finish_checks = |checks| {
	for entry in checks {
		match Middleware.ChunkCheck.finish(entry.check) {
			Err(reply) => return Err({ at: entry.at, reply })
			Ok({}) => {}
		}
	}
	Ok({})
}

## Runs the `AfterBody` layers in order.
after_body! = |layers, model, head, body| {
	var $body = body
	var $index = 0
	for layer in layers {
		for stage in layer {
			match stage {
				Middleware.Stage.AfterBody(check!) =>
					match check!(model, head, $body) {
						Ok(next) => { $body = next }
						Err(reply) => return Err({ at: $index, reply })
					}
				Middleware.Stage.BeforeBody(_) | Middleware.Stage.OnChunk(_) | Middleware.Stage.AfterHandler(_) => {}
			}
		}
		$index = $index + 1
	}
	Ok($body)
}

within_limit = |bytes, limit|
	match limit {
		Bytes(maximum) if List.len(bytes) > maximum => Err(too_large)
		Bytes(_) | ServerDefault => Ok({})
	}

within_streamed_limit = |bytes, limit|
	match limit {
		Bytes(maximum) if List.len(bytes) > maximum => Err(too_large)
		Bytes(_) | Unlimited | ServerDefault => Ok({})
	}

read_failure = |read|
	match read {
		HostBody.RequestRead.TooLarge => { end: Handler.StreamEnd.TooLarge, reply: too_large }
		HostBody.RequestRead.TimedOut => { end: Handler.StreamEnd.TimedOut, reply: Reply.error(HttpError.{ status: 408, message: "request body timed out" }) }
		HostBody.RequestRead.Closed => { end: Handler.StreamEnd.BadRequest, reply: Reply.error(HttpError.bad_request("request body stream is closed")) }
		HostBody.RequestRead.BadRequest => { end: Handler.StreamEnd.BadRequest, reply: Reply.error(HttpError.bad_request("invalid request body")) }
		HostBody.RequestRead.Failed => { end: Handler.StreamEnd.Failed, reply: Reply.error(HttpError.internal("request body read failed")) }
		HostBody.RequestRead.InvalidLimit => { end: Handler.StreamEnd.Failed, reply: Reply.error(HttpError.internal("request body read limit is invalid")) }
		HostBody.RequestRead.Chunk(_) | HostBody.RequestRead.End => { end: Handler.StreamEnd.Failed, reply: Reply.error(HttpError.internal("request body read failed")) }
	}

too_large = Reply.error(HttpError.{ status: 413, message: "request body too large" })

## The most the host returns in one read.
part_bytes = 16 * 1024
## A read of a whole body that asks for all of it.
whole_read_bytes = 18_446_744_073_709_551_615

list_get = |items, index|
	match List.get(items, index) {
		Ok(item) => item
		Err(_) => crash "Pipeline: index out of range"
	}

# Empty input and the nearest byte lengths around the chunk boundary must
# preserve the whole body when there are no chunk checks.
expect {
	layers : List(List(Middleware.Stage({}, [], {})))
	layers = []
	var $ok = Bool.True
	for length in [0, part_bytes - 1, part_bytes, part_bytes + 1] {
		bytes = List.repeat(42.U8, length)
		$ok = $ok and match pass_parts(layers, bytes) {
			Ok(result) => result == bytes
			Err(_) => Bool.False
		}
	}
	$ok
}

# A present check must still transform every chunk and finish with its state.
expect {
	check = Middleware.ChunkCheck.new({
		initial: 0.U64,
		step: |count, bytes| Ok({ state: count + List.len(bytes).to_u64(), bytes: List.map(bytes, |_byte| 7.U8) }),
		finish: |count| if count == (part_bytes + 1).to_u64() { Ok({}) } else { Err(too_large) },
	})
	layers : List(List(Middleware.Stage({}, [], {})))
	layers = [[Middleware.Stage.OnChunk(check)]]
	match pass_parts(layers, List.repeat(42.U8, part_bytes + 1)) {
		Ok(bytes) => bytes == List.repeat(7.U8, part_bytes + 1)
		Err(_) => Bool.False
	}
}

# Even an empty body must call finish when a check exists.
expect {
	check = Middleware.ChunkCheck.new({ initial: {}, step: |state, bytes| Ok({ state, bytes }), finish: |_state| Err(too_large) })
	layers : List(List(Middleware.Stage({}, [], {})))
	layers = [[Middleware.Stage.OnChunk(check)]]
	match pass_parts(layers, []) {
		Err(stopped) => stopped.at == 0
		Ok(_) => Bool.False
	}
}

## Duplex retains middleware state in Roc while the host waits on both directions.
duplex! = |layers, begin!, model, head, request| {
	end = List.len(layers)
	if head.version != Http.Version.Http20 { return { at: end, reply: Reply.status(501) } }
	stream = match request.body {
		Http.RequestBody.Stream(value) => value
		Http.RequestBody.Bytes(_) | Http.RequestBody.Empty => return { at: end, reply: Reply.status(500) }
	}
	match head.streamed_body_limit {
		Bytes(bytes) => stream.limit_streamed!(bytes)
		Unlimited => stream.limit_streamed!(18_446_744_073_709_551_615)
		ServerDefault => {}
	}
	match begin!(model, head) {
		Err(reply) => { at: end, reply }
		Ok(started) => {
			checks = checks_of(layers)
			sink = started.sink
			interest = started.interest
			reply = Reply.stream(|writer| duplex_loop!(stream, writer, checks, sink, interest, Bool.False))
				.with_status(started.status).with_headers(started.headers)
			{ at: end, reply }
		}
	}
}

duplex_loop! : Http.RequestStream, ResponseWriter, List({ at : U64, check : Middleware.ChunkCheck }), Handler.DuplexSink, Handler.Interest, Bool => Try({}, [StreamClosed])
duplex_loop! = |stream, writer, checks, sink, interest, ended| {
	mask : U8
	mask = match interest {
		Handler.Interest.Read => 1
		Handler.Interest.Write => 2
		Handler.Interest.Both => 3
	}
	if ended and mask != 2 { return Err(StreamClosed) }
	ready = ResponseWriter.wait!(writer, stream, mask)
	if ready == 0 or ready > 3 { return Err(StreamClosed) }
	var $checks = checks
	var $ended = ended
	input = if ready == 1 or ready == 3 {
		match stream.read!(part_bytes) {
			HostBody.RequestRead.Chunk(bytes) => {
				passed = match pass_checks(checks, bytes) { Ok(value) => value Err(_) => return Err(StreamClosed) }
				$checks = passed.checks
				Chunk(passed.bytes)
			}
			HostBody.RequestRead.End => {
				match finish_checks(checks) { Ok({}) => {} Err(_) => return Err(StreamClosed) }
				$ended = Bool.True
				End
			}
			other => {
				$ended = Bool.True
				Failed((read_failure(other)).end)
			}
		}
	} else { Idle }
	match sink.ready!(Handler.DuplexEvent.{ input, writable: ready == 2 or ready == 3 }, writer)? {
		Await(next) => duplex_loop!(stream, writer, $checks, next.sink, next.interest, $ended)
		Finish(trailers) => ResponseWriter.finish!(writer, trailers).map_err(|_| StreamClosed)
	}
}
