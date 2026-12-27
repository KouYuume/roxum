# Generated streaming contracts

Run `python3 tools/check.py --only test-grpc-streaming` with the pinned compiler
and Python 3.13. Generated grpcio clients exercise all four RPC forms over TCP
and Unix sockets with both allocator modes. TCP coverage includes direct TLS
with a verified server certificate and negotiated `h2`. The interpreter runs one server
thread per process. The dev and speed backends run two. Regenerate the committed service with
`python3 tests/grpc-streaming/regenerate.py --write` after changing its schema.

The upload fixture checks empty and multiple input messages, fragmented and coalesced envelopes, truncated input, and rejection before client half-close.

The generated duplex client waits for its first acknowledgement before sending its second request. A separate call receives final status while its request iterator is still open. Both half-close orders run over direct TLS, cleartext TCP and Unix sockets, and through the TLS proxy. A direct HTTP/2 peer withholds stream credit after 8 KiB of a large reply. While output is blocked, a separate Echo must observe the input counter increase by exactly one before five seconds elapse. The peer then resets the stream or restores credit and checks the completed envelope and error trailers. A small input also forces a codec allocation failure while output is stalled, exercising both reset and successful delivery of the remaining bytes followed by status 8.

The server-streaming fixture covers ordered output, zero-message success, initial/trailing metadata,
application failure before and after output, invalid success-as-failure status,
message encoding/count/payload bounds, execution expiry after a message, and Unary
coexistence. A raw HTTP/2 client releases a producer latch only after receiving
the first complete envelope, then verifies ordered output and one final status.
For deadline expiry, the raw client sends one request with no `grpc-timeout`,
one with `1S` and one with `5S`. The two-second service cap applies unless the
client asks for a shorter deadline. Each call must return one complete message
and terminal trailers with exactly one status 4 and one `deadline%20exceeded`
diagnostic. Both the raw and grpcio checks allow one millisecond for clock
rounding and less than a second for delivery. This excludes a timeout
synthesized locally by grpcio at five seconds. Multiple short header names and
values exercise the host's inline Roc-string ownership across trailer conversion.

The same assertions run through a hash-pinned nginx TLS proxy with both TCP and
Unix HTTP/2 upstreams. The example under `integrations/roxum-grpc/example` also
exercises streaming from extracted artifacts through the release verification.

## Resource and lifecycle acceptance

`acceptance.roc` allows two concurrent requests and one writer per worker process.
Requests in that process share an 8 MiB [request memory budget](../../docs/guides/deployment.md#limits-and-overload)
that governs admission and outbound reads.
Direct TLS, cleartext TCP and Unix listeners exercise these workloads.

| RPC | Workload and observable result |
|---|---|
| Server-streaming | Withhold credit after 8 KiB, complete a Unary RPC on the same connection, then restore credit and receive 8,192 ordered 4 KiB messages. Repeat resets during blocked output and after a Unary probe observes the producer entering its wait with credit for both messages, and disconnect blocked clients. |
| Client-streaming and bidirectional | Send 2,048 ordered 16 KiB payloads per call. Pause the request iterator at 4, 16 and 32 MiB. A concurrent Unary probe confirms application consumption before each RSS sample. Submit returns the final count; Chat acknowledges each checkpoint before more input is sent. |
| Interrupted input | Reset the stream or close the connection with a partial envelope after an application-observed marker. After a reset, start a new Submit on the same connection. After disconnect, use a new connection. Hold Submit open while a Unary probe confirms its marker, accounting for both request slots. A subsequent Watch must also acquire the sole writer and finish while the probe connection stays open. |
| Deadline expiry | Withhold credit partway through a duplex response. A later client-streaming deadline expires on incomplete input. Restore duplex credit and check both calls' wire status (`DEADLINE_EXCEEDED`) and the incomplete response prefix. |
| Shutdown | Signal the server after a duplex acknowledgement. On TCP, send a second message and half-close after GOAWAY. Require its acknowledgement, final OK and a clean exit. Direct TLS also requires authenticated EOF. On Unix, keep the request open past the drain timeout and require a forced exit and a diagnostic for the cut connection. |

Watch, Submit and Chat sample the server process tree's RSS at 4, 16 and 32 MiB.
Each sample must include positive RSS values for the supervisor and every original
worker. The RSS check allows up to 8 MiB of growth over the 4 MiB sample on compiled
backends. Interpreter RSS includes its compiler heap and is recorded for observation.
All backends check the worker PID set before shutdown.

Before cancelling a blocked Watch, the pressure check observes a positive
`roxum_requests_in_progress` gauge. It waits for zero after reset or disconnect
before probing for progress. Each observation has a five-second deadline.
The direct listeners log `pressure-<connection>-<stream>` as the request ID.
The reset diagnostic includes the same ID so that repeated stream numbers
on different connections can be matched to admission outcomes.

Writer recovery must observe HTTP 200 before the five-second deadline, retrying
only an admission rejection (503). Input checkpoints have five seconds after
interruptions and 20 seconds during long uploads. The Chat acknowledgement and
the subsequent Echo share that checkpoint deadline. Each Echo probe gets at
most five seconds or the remaining time, whichever is shorter.
A result observed at or after the deadline fails the check. The raw Echo probe requires HTTP 200 and exactly one final `grpc-status` field with value 0.

The TLS-proxy pressure workload uses 256 output messages within the 30-second
write deadline. Memory checks use direct listeners. The allocator and HTTP/2
engine suites exercise allocation faults and ownership separately.
