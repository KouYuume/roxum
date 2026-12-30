import Handler
import HttpError
import MultipartBody
import Reply
import RequestHead

## A multipart/form-data upload too large to hold, field by field as it arrives
##. A small form reads simpler with `Extract.Multipart`.
##
## - `begin!` runs before the first chunk callback, and returns the state to start from.
## - `field!` runs at the start of each field, with its name, `filename`, and
##   `content_type`. `filename` is what the client wrote: never use it as a path.
## - `chunk!` gets the bytes of the current field in parts, cut anywhere.
## - `done!` runs after the closing delimiter and returns the reply.
## - `abort!`, which may be left out, runs as for `Handler.streaming`.
##   It receives the last successful callback's state, even if several
##   fields arrived in the same chunk.
##
## Exactly one Content-Type field must specify multipart/form-data with a boundary.
## Field names match regardless of ASCII case. Missing, repeated or invalid fields
## get 415 before `begin!`. A malformed body gets 400 and a body past `limits` 413.
Multipart :: [].{
	Callbacks(model, state, tag, provided) := {
		begin! : model, RequestHead(tag, provided) => Try(state, Reply),
		field! : state, MultipartBody.FieldHead => Try(state, Reply),
		chunk! : state, List(U8) => Try(state, Reply),
		done! : model, state => Try(Reply, Reply),
		abort! : state, Handler.StreamEnd => {} ?? |_state, _reason| {},
		limits : MultipartBody.Limits ?? MultipartBody.Limits.{},
	}

	## The callbacks for `Handler.streaming`.
	streaming : Multipart.Callbacks(model, state, tag, provided) -> Handler.Streaming(model, { parser : MultipartBody.Parser, inner : state }, tag, provided)
	streaming = |callbacks| Handler.Streaming.{
		begin!: |model, head|
			match MultipartBody.request_boundary(head.headers) {
				Err(NotMultipart) => Err(Reply.error(HttpError.{ status: 415, message: "expected a multipart/form-data Content-Type" }))
				Ok(boundary) => {
					inner = (callbacks.begin!)(model, head)?
					Ok({ parser: MultipartBody.new(boundary, callbacks.limits), inner })
				}
			},
		chunk!: |state, bytes|
			match MultipartBody.feed(state.parser, bytes) {
				Err(failure) => reject!(callbacks.abort!, state.inner, failure_reply(failure))
				Ok(fed) => {
					var $inner = state.inner
					for event in fed.events {
						result = match event {
							Field(head) => (callbacks.field!)($inner, head)
							Data(data) => (callbacks.chunk!)($inner, data)
						}
						match result {
							Ok(next) => {
								$inner = next
							}
							Err(reply) => return reject!(callbacks.abort!, $inner, reply)
						}
					}
					Ok({ parser: fed.parser, inner: $inner })
				}
			},
		done!: |model, state|
			match MultipartBody.finish(state.parser) {
				Err(failure) => {
					(callbacks.abort!)(state.inner, Handler.StreamEnd.Rejected)
					Err(failure_reply(failure))
				}
				Ok({}) => (callbacks.done!)(model, state.inner)
			},
		abort!: |state, reason|
			match reason {
				Handler.StreamEnd.MultipartRejected => {}
				_ => (callbacks.abort!)(state.inner, reason)
			},
	}
}

reject! = |abort!, inner, reply| {
	abort!(inner, Handler.StreamEnd.Rejected)
	Err(Reply.ChunkAborted(reply))
}

failure_reply = |failure|
	match failure {
		Invalid => Reply.error(HttpError.bad_request("invalid multipart body"))
		TooLarge => Reply.error(HttpError.{ status: 413, message: "multipart body too large" })
	}
