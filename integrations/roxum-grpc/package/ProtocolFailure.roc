import pf.Reply
import GrpcMetadata

ProtocolFailure := [].{
	limits = { status_bytes: 128.U64, metadata: GrpcMetadata.defaults }

	text_fallback = |failure| |code, message|
		diagnostic(failure, code, message) ?? Reply.text("gRPC response failure").with_status(500)

	empty_fallback = |failure| |code, message|
		diagnostic(failure, code, message) ?? Reply.status(500)
}

diagnostic = |failure, code, message|
	failure(code, message, [], ProtocolFailure.limits)
