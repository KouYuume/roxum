app [program] { grpc: "../package/main.roc", pf: platform "../../../platform/main.roc", service: "generated/main.roc", wire: "../../../libraries/roc-protobuf/package/main.roc" }

import pf.IpAddr
import pf.Log
import pf.Router
import pf.Server
import service.GreeterService
import service.Greeting
import service.ReplyText
import wire.ProtobufWire
import grpc.GrpcClientStream
import grpc.GrpcServerStream
import grpc.GrpcUnary
import grpc.GrpcMetadata
import grpc.GrpcStatus

Model := {}

program = { init!, routes: Router.build(routes, {}) }

init! : {} => Try({ model : Model, listen : Server.ListenOptions }, [StartupErr(Str)])
init! = |{}| Ok({
	model: {},
	listen: {
		endpoint: Server.Endpoint.Tcp({ address: IpAddr.V4((127, 0, 0, 1)), port: 0 }),
		protocol: Server.Protocol.Http2,
		threads: Server.Threads.Fixed(2),
		timeouts: Server.Timeouts.defaults,
		limits: { maximum_body_bytes: 4096 },
	},
})

# Greet adds "Hello ". The shared streaming budget also allows Watch's
# two-byte suffix and a wider Protobuf length prefix at the 2 MiB boundary.
unary_bytes = 1024.U64

streaming = GrpcServerStream.defaults

routes = GreeterService.register(
	Router.new,
	{ call_greet!: greet!, call_watch!: watch!, call_countgreetings!: count_greetings!, duplex_converse: converse },
	{
		unary: { request_bytes: unary_bytes, response_bytes: unary_bytes + 6, status_bytes: 128, metadata: GrpcMetadata.defaults },
		streaming: { ..streaming, response_bytes: streaming.request_bytes + 9 },
	},
	ProtobufWire.default_limits,
)

greet! = |_model, Greeting.(input), metadata| {
	Log.info!("Greeting RPC received")
	if Str.is_empty(input.name) {
		return Err(GrpcUnary.failure(GrpcStatus.Code.InvalidArgument, "name is required"))
	}
	Ok(
		GrpcUnary.Response.{
			message: ReplyText.{ greeting: "Hello ${input.name}" },
			initial: [GrpcMetadata.Entry.Text("service", "greeter")],
			trailing: List.keep_if(
				metadata,
				|entry| match entry {
					GrpcMetadata.Entry.Binary(name, _) => name == "request-bin"
					_ => Bool.False
				},
			),
		},
	)
}

watch! = |_model, Greeting.(input), _metadata| {
	if Str.is_empty(input.name) {
		return Err(GrpcUnary.failure(GrpcStatus.Code.InvalidArgument, "name is required"))
	}
	Ok(
		GrpcServerStream.response(
			0.U32,
			|index| {
				if index == 3 {
					Ok(Done([]))
				} else {
					Ok(Next(ReplyText.{ greeting: "Hello ${input.name} ${index.to_str()}" }, index + 1))
				}
			},
		),
	)
}

count_greetings! = |_model, _metadata| Ok(
	GrpcClientStream.consume(
		0.U64,
		|count, _greeting| Ok(count + 1),
		|count| Ok(GrpcUnary.response(ReplyText.{ greeting: count.to_str() })),
	),
)

converse = {
	begin!: |_model, _metadata| Ok({ state: { pending: [], ended: Bool.False }, initial: [] }),
	receive!: |state, input| match input {
		End => Ok({ ..state, ended: Bool.True })
		Message(Greeting.(greeting)) => {
			if state.pending.len() >= 8 {
				return Err(GrpcUnary.failure(GrpcStatus.Code.ResourceExhausted, "too many pending greetings"))
			}
			Ok({ ..state, pending: state.pending.append(ReplyText.{ greeting: "Hello ${greeting.name}" }) })
		}
	},
	next!: |state| match state.pending.first() {
		Ok(reply) => Ok(Send(reply, { ..state, pending: state.pending.drop_first(1) }))
		Err(_) => if state.ended {
			Ok(Finish([]))
		} else {
			Ok(Read)
		}
	},
}
