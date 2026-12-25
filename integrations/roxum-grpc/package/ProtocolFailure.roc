import pf.Reply
import GrpcMetadata

ProtocolFailure := [].{
	text_fallback = |failure| |code, message|
		diagnostic(failure, code, message) ?? Reply.text("gRPC response failure").with_status(500)

	empty_fallback = |failure| |code, message|
		diagnostic(failure, code, message) ?? Reply.status(500)
}

diagnostic = |failure, code, message|
	failure(code, message, [], { status_bytes: 128, metadata: GrpcMetadata.defaults })
