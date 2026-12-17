import Http

HostStream := [].{
	## Sends the head of a streamed response (its status and headers; the
	## body is ignored) and returns the stream's token, or 0 when it did not
	## start. This includes HEAD, 204, 205, 304, a 503 at the stream limit,
	## or a disconnected client. While the body is quiet for
	## `keep_alive_milliseconds` (0 for never), the host writes
	## `keep_alive_bytes`. With `ends_on_drain`, a drain ends the body at the
	## function's next wait. The content-length argument is the body's length,
	## sent as `Content-Length`, or the largest `U64` when it is not known.
	## The gzip flag compresses the body as it goes; its head says so already.
	## The final argument supplies the route label before output can complete.
	start! : Http.Response, U64, List(U8), Bool, U64, Bool, Str => U64
	## Writes the next part of the body; false when the stream is over.
	write! : U64, List(U8) => Bool
	abort! : U64 => {}
	try_write! : U64, List(U8) => U8
	finish! : U64, List(Http.ResponseHeader) => U8
}
