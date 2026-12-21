import Handler
import Http
import Middleware
import Reply
import RequestHead

# Fuzz-only stand-in for platform/Pipeline.roc, which reads request bodies
# from the host and so needs the full Http.RequestBody. The fuzz target only
# probes routes; it never runs a handler or a stage.
Pipeline :: [].{
	without_body! : List(List(Middleware.Stage(model, tag, provided))), model, RequestHead(tag, provided), (RequestHead(tag, provided) => Reply) => { reply : Reply, made : Bool }
	without_body! = |_layers, _model, head, make!| { reply: make!(head), made: Bool.True }

	run! : List(List(Middleware.Stage(model, tag, provided))), Handler(model, tag, provided), model, RequestHead(tag, provided), Http.Request => Reply
	run! = |_layers, _handler, _model, _head, _request| Reply.status(500)
}
