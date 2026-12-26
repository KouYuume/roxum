import pf.RequestExecution
import pf.Respond
import ProtocolFailure
import GrpcWire
import GrpcStatus

GrpcDecode := [].{
	message! = |bytes, decode|
		map_result(RequestExecution.decode_bytes_with_response!(bytes, exhausted_response, decode))

	duplex_message! = |bytes, remaining, decode|
		map_result(RequestExecution.decode_bytes_with_completion!(bytes, { remaining, trailers: exhausted_response.trailers }, decode))
}

map_result = |decoded| {
	result = decoded.map_err(
		|reason|
			match reason {
				Exhausted => (GrpcStatus.Code.ResourceExhausted, "message allocation limit")
				Unavailable => (GrpcStatus.Code.Internal, "decoder unavailable")
			},
	)?
	result.map_err(|_| (GrpcStatus.Code.InvalidArgument, "invalid Protobuf message"))
}

error_reply = ProtocolFailure.empty_fallback(GrpcWire.failure)

exhausted_response = Respond.to_response(error_reply(GrpcStatus.Code.ResourceExhausted, "message allocation limit"))
