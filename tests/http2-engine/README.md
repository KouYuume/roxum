# HTTP/2 engine checks

Run `zig build test-http2-engine` for memory, failure, header validation, and output
cursor, stale readiness token, failed owner-initialization, and bounded request-input
ownership/state/allocation-failure unit checks. `zig build test` includes them.

Run `zig build test-http2-wire` for independent hyper-h2 wire checks. The command
creates a local venv under `zig-out/http2-engine/`, installs the hashed dependencies
in `requirements.txt`, and launches the loopback-only fixture. Python 3.10+ with
venv support is required; the first run needs PyPI access. `tools/check.py` includes
this group, and the Linux test image provides `python3-venv`.

The fixture uses the host's kqueue/epoll backend and nonblocking connection owner.
It echoes finite request bodies after input EOF and writes at most seven socket
bytes at a time. Request and response allocations are poisoned on release. Each
connection gets at most 32 steps per turn; runnable work is continued without
waiting for another edge.
The client checks exact response bytes, completion, rejection, and subsequent
connection reuse. A separate trailer exchange verifies final fields before EOF,
empty-body completion with zero credit, and exact-credit nonempty-body completion.
Unit tests cover field byte/count boundaries, duplicate completion, reset and
allocation-failure cleanup. It covers output credit 15/16/17, input body limits
4095/4096/4097, header-list accounting 1023/1024/1025, sixteen admitted streams,
reset isolation, and disconnect with a flow-controlled response still retained.
Separate connections hold 15/16/17 requests open, synchronize with PING ACK, and
verify admission counts. Valid counts exercise reset/completion cleanup and slot
reuse. A raw seventeenth HEADERS bypasses the client's admission check; after
SETTINGS acknowledgment, nghttp2 rejects it with PROTOCOL_ERROR GOAWAY and the
last accepted stream ID. Fixture counters verify that it never reaches the
observer, and engine destruction checks that session allocations are released.
Two-connection cases shrink socket buffers and wait for an actual blocked write
before checking that another connection completes. They then verify writable
resumption or abort cleanup, malformed-preface isolation, connection-slot reuse,
and complete responses after TCP write-half closure. Engine destruction checks
allocation cleanup on both successful and interrupted connections.
The incremental exchange receives three independently submitted chunks, withholds
stream credit between them, and completes another response while the writer is
blocked. Final trailers complete at zero remaining stream credit. Unit checks
also cover chunk-limit boundaries, connection-credit exhaustion across multiple
frames, partial output, allocator failure and reset cleanup.
This is a host-engine contract test, not a supported Roc HTTP/2 listener.

For another supported target, build `zig build http2-engine-fixture
-Droc-target=arm64musl` (or `x64musl`), then run `verify.py` with the resulting
`zig-out/bin/http2-engine-server` on the matching OS/architecture. Build target
variants sequentially: they share the installed executable path.

Request input uses per-stream header/body limits and a shared 128 KiB connection
allocation budget by default. The fixture copies callback data, excludes trailers from the
initial header snapshot, and frees input on reset or disconnect. Wire checks
verify retained path metadata and body fragments across callback batches.

The fixture-only `ROXUM_TEST_HTTP2_INPUT_BUDGET` override selects a smaller budget
for rejection tests. A 2 KiB run verifies stream-local reset, unrelated stream
progress, and capacity reuse after repeated failures. Path diagnostics in responses
contain at most 64 path bytes plus the original length; long-path tests cover
request-header accounting immediately below, at, and above the 1024-byte limit.

The fixture uses the host's finite stream registry to join input storage and
request leases. Unit checks cover EOF-gated execution, one-shot cancellation,
closed running-slot retention, stale completion, input-budget failure, and the
15/16/17-slot boundary. These do not establish production worker integration or
cancellation of Roc effects.

Finite echo responses now pass through `Owner.respondOwned` as synthetic Roc ABI
values. Their allocation count returns to zero before transport output advances,
and freed bytes are poisoned. `test-http2-engine` also runs response submission
checks against the real engine for stale/closed tickets, duplicate submission,
conversion and allocation failure, and serialized output after Roc cleanup. This
fixture does not invoke Roc application code or the production request scheduler.

`Owner.requestOwned` checks execution identity and protocol state before consuming
input into Roc-owned metadata/body. The fixture echoes those owned bytes, with
normalized ordinary header counts, and resets stream-local conversion failures.
Ownership tests cover duplicate handoff, stale/closed/unclaimed tickets, pending
reset, completed response, failed session, reentrancy, and each scratch/Roc
allocation failure. Requests survive protocol closure until generated cleanup;
leases remain claimed until explicit finish, including on conversion failure.

The fixture-only `ROXUM_TEST_HTTP2_METADATA` mode claims initial metadata before
body EOF and returns a synthetic finite Roc ABI response. Independent-client
checks complete sixteen replies with request input still open, send late DATA and
trailers or reset, and reuse released slots. Late DATA still exercises the engine's
4095/4096/4097-byte body boundary. Registry unit tests cover one-shot metadata
admission, retained partial input, early-finish discard, reset/disconnect, expiry,
and allocation/limit failures after claiming. Production Roc dispatch uses metadata admission;
[listener checks](../http2-listener/README.md) exercise its suspended body reader.
This isolated fixture does not execute Roc middleware or body effects.

Engine unit tests also exercise incremental input directly with fragmented wire
frames. They cover pending/EOF ordering, copied callback bytes, empty destinations,
16 KiB queue/window boundaries, the 65,535-byte pre-SETTINGS flight, consumption
versus buffering, padding, reset/cancellation credit, repeated reads beyond the
finite body cap, and peer progress while another input is stalled. Connection and
worker budgets include queue capacity and allocation overhead; boundary and
backing-allocation failures verify stream-local rejection and recovered credit.
These tests use the actual nghttp2 parser and serialized WINDOW_UPDATE frames;
they do not establish production incremental-reader or Roc scheduling support.
