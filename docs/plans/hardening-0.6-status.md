# 0.6 hardening review status

The [December 28 review](#follow-up-on-december-28-2026) records the remaining
verification required on a single candidate tree.

## Baseline on December 4, 2026

Reviewed by Codex against develop commit `3637c3e8`, starting from release
`v0.5.0` (`5b58b047`). The merged tree `cba4625e4e05` matches the tree
that passed all 665 release-check jobs on arm64mac with Roc 0.1.0-RC2 and
Zig 0.17.1. This baseline predates the changes below. The runner selects
speed, dev and interpreter and arena and tracking where configured.
Use `git diff --name-only v0.5.0 3637c3e8` to reproduce the change inventory.

## Findings and verification

| Area | Evidence and disposition |
|---|---|
| Python dependencies | On December 4, the ten open Dependabot alerts cover five advisories. Both the gRPC example and unary test pin setuptools (GHSA-xmj3-9gf7-h52w, GHSA-h35f-9h28-mq5c, GHSA-5rjg-fvgr-3xxf). The HTTP/2 test and transport spike each pin h2 (GHSA-6hr6-w5qg-qmwg) and hpack (GHSA-8v8h-hg4w-mvq2). Updated all four manifests to hashed wheels for setuptools 84.1.0, h2 4.4.1 and hpack 4.2.0 as applicable. In a fresh CPython 3.10.21 environment on arm64mac, the example and wire manifests installed together with hashes enforced. pip check, service stub generation and importing the generated client passed. The distributed gRPC example installs Python tooling on developer machines. The Roc server runs independently. |
| Interoperability | On arm64mac, the HTTP/2 wire, gRPC unary and gRPC example check groups passed. The spike's independent client passed its multiplexing and disconnect checks after rebuilding the spike from this tree. On Linux arm64 a fresh virtual environment accepted the hashed wheels, imported the HTTP/2 client and ran the Python gRPC compiler. |
| Request ownership | Traced the new direct heap pointer in ArenaEnvironment.hostAllocator and streamHostAllocator to HostAllocator allocation and deallocation. The stream allocator uses the detached heap after adoption, and releaseStream deinitializes that heap. Decoder-owned frees take the decoder allocator path. The 36 tests rooted at platform/host/allocator/arena.zig passed on Darwin arm64 and Linux arm64, including reset, stream detach, worker clone, alignment and budget recovery. Wait registration and wake ordering are covered below. |
| Host cleanup | The changed host files contain one public Zig function name that occurs just once across tracked Zig files, beginStreamStep. Checked the entire repository for the name and traced the internal request_debug imports. HTTP/1 uses beginRequest with deferred endRequest, and the server handles the HTTP/2 request label. The function is neither a hosted ABI export nor a Roc API. Removed it and verified the debug/crash log contract with `python3 tools/check.py --only test-m9b-4` on arm64mac. This search covers named functions only. |

## Integration and distribution checks

Removing the unused host helper changed the local core source digest. Three of
the four dependency manifests are also inputs to the gRPC compatibility digest.
Regenerated the local manifest and verified the platform and all 13 integration
entries. On arm64mac, the package identity, manifest and release-bundle checks
(`test-m9p1`, `test-m9p2`, `test-m9p3`, `test-m13a`) passed. The release
check installed the pinned clients in fresh environments and exercised the
packaged TLS listener and distributed gRPC service.

Followed the shared requirements through direct installs and the HTTP/2
listener setup script. The additional groups `test-http2-roc`,
`test-http2-listener`, `test-grpc-wire`, `test-grpc-streaming`, `test-files`,
`test-sse-subscription` and `test-inbound-tls` passed on arm64mac.

## Wait registration and blocking completion

Reviewed the scheduler starting at `9365935`. A fiber numbers successive waits
across pool reuse. A wake may arrive before the scheduler registers the wait.
A later notification carrying an older serial could overwrite the pending wake:
the regression test expected one runnable fiber and collected zero. The registry
now retains the highest notified serial. Under its mutex it checks slot ownership
before reading the suspended fiber's wait state. The registry slot lives outside
the wait record that a running fiber resets.

A second test delivers a real socket event and a wake for the same wait. It
checks both orders of event consumption and expiry collection, rejects a replayed
event, and observes a single runnable fiber. A separate case consumes readiness
first, registers a different fiber in the same slot and delivers both a stale
completion and the old event. The new wait still expires once at its own deadline.

Blocking workers publish completion after the final access to the fiber, under
the wait registry lock. A caller resumed by that notification already sees the
completed job. An independent wake while the job is still running uses the
existing 50 ms recheck. The ordinary and ThreadSanitizer scheduler suites passed
on macOS arm64 (130 tests per run) and Linux arm64 (131).
The HTTP/2 Roc fixture and graceful shutdown passed on both platforms. File I/O
and gRPC streaming also passed across their configured arm64mac variants.

## Wait registry allocation failures

At `33d0647`, removing a wait decremented the registered count before a
fallible append to the free-slot list. The deadline collector could also remove
a socket watch and its entry before the ready list had room for the fiber.
Production propagates these errors to worker exit. The ordering matters to the
registry contract even when the process cannot continue serving that request.

The registry reserves space to recycle each slot when it grows. Returning a
slot after a failed watch, socket event or timeout now requires no allocation.
The Roc thread reserves room for a valid event under the registry mutex before
taking ownership. Stale events do not grow the queue. Expiry collection reserves
one destination entry before removing the watch. If a batch stops early, earlier
entries belong to the ready list and remaining waits stay registered.

Fault-injection checks cover a delivered socket token with an empty destination,
a two-fiber expiry batch with space for one, and retry after either failure.
The remaining socket watch delivers its token after expiry collection runs out
of space. Separate checks fail each of the two registry-growth allocations,
then register and collect the same suspended fiber once.
A failed OS watch also returns its slot for reuse. The ordinary and
ThreadSanitizer scheduler suites passed on macOS arm64 (133 tests per run)
and Linux arm64 (134 per run). Replaying a token in the registry test uses
the token retained by the test caller. The production poll loop exits the worker
on an unhandled error. The acceptor also exits if its shared work queue cannot
accept a collected fiber. The HTTP/2 Roc fixture and admission checks passed
on arm64mac and arm64musl. Graceful shutdown and the three platform-package
checks also passed on arm64mac.

## File-open cancellation

At `32acc7c`, the hosted file-open effect deferred releasing its Roc path
until function return. A pending stop after the blocking open permanently
suspends the request fiber, so that defer could be skipped on either result.
Request teardown reclaims the request heap, but cannot release a reference
the effect held to a persistent string.

The effect now releases the path once the blocking job has finished borrowing
its bytes. On success it stores the descriptor in the fiber before processing
the stop. Request teardown closes that descriptor. A regression test enters
the hosted effect on a stopped fiber with a heap-backed persistent path. Both
a valid root and an invalid handle must cancel without leaking the path, and
only the successful open may leave a descriptor for teardown. The test uses
the synchronous blocking-job fallback to make the cancellation point deterministic.
It passed in ordinary and ThreadSanitizer builds on macOS arm64 and Linux
arm64. The file-serving integration suite passed all six allocator/backend
combinations on each platform, including interrupted transfers.

## Compression input ownership

At `5de109e`, the gzip and bounded decompression effects deferred the input
list's reference release until after the stream stop check. Cancellation can
suspend the fiber permanently at that check. Request teardown reclaims the
request heap, but cannot drop the effect's reference to a persistent list.

Both effects now drop the input as soon as the blocking job returns. The
worker has finished borrowing its bytes by then. Successful jobs release their
native output after copying it to Roc and before the stop check. The gzip
failure path returns the ABI's empty byte list directly.

The cancellation regression runs a fiber with a pending disconnect and a
persistent input backed by a leak-checking allocator. It covers gzip encoding,
successful decoding at the output limit, decoding one byte over the limit,
and invalid input. The job runs synchronously in this test. The integration
tests exercise the scheduled effects through response compression and HTTP
client decoding. The regression passed with and without ThreadSanitizer on
macOS arm64 and Linux arm64. Both integration suites passed all six
allocator/backend combinations on each platform.

## TCP lease cleanup

At `390a180`, returning a discarded or broken TCP connection cleared its
scope list twice: once in the release effect and again in `Connection.close`.
The first clear reset the list, so the second saw an empty list. The close
path now owns that cleanup; a reusable connection still clears its scopes
before returning to idle.

On cancellation or crash, request teardown calls `closeHeldBy` before the
fiber returns to its pool. A socket-pair test assigns two leases in the same
origin pool to different holders. After one holder is abandoned, its handle
is stale, its scope storage is released, and the other socket sees EOF.
The other holder retains its scope; repeating cleanup and then discarding
and returning that last lease removes the empty origin pool. The test passed
with and without ThreadSanitizer on macOS arm64 and Linux arm64. The TCP and
HTTP client integration groups passed all six configurations on both platforms.

### TCP lease handle limits

At `2411fbe`, the handle encoded a 16-bit connection slot even though the
configured per-origin limit could exceed 65,536. A process-wide 32-bit
generation counter wrapped and could eventually identify another lease.

The worker now issues opaque, nonzero 64-bit IDs under the pool lock. An
active lease table maps each ID to its pool and connection. Returning a
connection, failing to open it, or closing it during request teardown removes
the entry before the slot can be reused or the origin pool dropped. The table
retains capacity for reuse. If it cannot grow, acquisition returns `TcpBusy`
and wakes the next waiter for the available connection. A fault-injection
test checks that the failed registration consumes no ID or slot and that
a later registration succeeds.
Once the worker has used the final ID, further acquisitions return `TcpBusy`
until worker restart. Pool limits and the Roc handle type are unchanged.

The host boundary test registers and releases connections at slot indices
65,535, 65,536 and 65,537, using the last three available IDs. It verifies
lookup while lent, rejection after release, and refusal to wrap. The focused
lease tests passed with and without ThreadSanitizer on macOS arm64 and Linux
arm64. The TCP, HTTP client and PostgreSQL integration groups passed on both.

### HTTP/1 unread chunked bodies

At `cc9066b`, keep-alive recovery skipped unread bytes already decoded by
the event loop when counting discarded bytes. It also advanced its local
decoder without checking the framing allowance applied by ordinary reads.
Recovery now counts all unread decoded bytes against the drain budget and
checks total wire bytes through the terminal chunk. It commits the counters
and the next request boundary together on success.

Socket-pair tests cover a partly read prefetched prefix, limits below, at
and above the unread length, and parsing the next pipelined request. A
counter-boundary test covers framing totals one byte below, at and one byte
above the allowance. Both passed on macOS arm64 and Linux arm64.

### HTTP/1 authority and forwarded addresses

The HTTP/1 parser shares an authority tracker between the Host field,
absolute-form targets and CONNECT targets. Host permits an empty value.
HTTP(S) absolute-form requires a host and rejects userinfo. CONNECT syntax
requires both a host and port digits; the request bridge does not expose a
CONNECT tunnel to the application.

Four counters recorded lengths used only to detect a nonempty component.
The tracker now records presence for the host, port digits, IPvFuture
version digits and IPvFuture value. Its size on macOS arm64 fell from 96
to 64 bytes. Port range checks still use the numeric value. Tests distinguish
a zero port from an empty or omitted port and a percent-encoded host from
an empty one. Existing parser tests exercise fragmented input, malformed
escapes, IP literals and the port limit.

The proxy-headers integration bases trust on the direct peer address.
Its trusted-peer path reads forwarded addresses independently of the
request-target authority. The integration fixture checks repeated fields,
bracketed IPv6 with a port, malformed addresses and forwarding-field removal
for an untrusted peer. The fixture passed on all six backend and allocator
combinations on macOS arm64 and Linux arm64. The Zig test suite also passed
on both platforms.

### HTTP/1 response framing

Buffered responses and written responses of known or unknown length now
share the final header validation and encoding step. After selecting the
framing plan, the bridge rejects application framing fields and
HTTP/1 trailers, then passes application headers and host-generated fields
to the encoder. The buffered path owns the Roc response through the write
and releases it on encoding failure. Both written paths borrow the response
while copying the head into the connection's response buffer.

Wire tests cover a known-length HTTP/1.0 body, which can be delimited
without forcing a close, and a known-length HEAD response, which reports
the representation length and sends no body. Existing cases cover unknown
lengths with chunking on HTTP/1.1 and connection close on HTTP/1.0. An
ownership test checks that both written modes reject an application
Content-Length and that the buffered path releases the same response.
The Zig suite and all six file-serving integration configurations passed on
macOS arm64 and Linux arm64.

### HTTP/1 partial writes and error responses

A streamed chunk consists of its size line, payload and trailing CRLF.
After a short write, the body writer now advances through the slices once,
dropping whole slices and retaining the unwritten suffix of a partial
slice. This removes the separate sum of all remaining slice lengths.
Tests check the exact chunk and terminal bytes at every first-write split.
With one byte left, they check zero progress, exact completion and a writer
reporting one byte too many. A failed stream closes at teardown.

The buffered encoder has separate boundary tests for the combined header
count, maximum head size, coalesced and borrowed bodies, and partial writes.
Host-generated error responses use a separate fixed buffer and specify zero
content length and connection close. Existing tests cover each error status
for HTTP/1.0 and HTTP/1.1. The Zig suite and all six SSE subscription
integration configurations passed on macOS arm64 and Linux arm64.

### HTTP/1 request limits and error responses

At `8624f6f`, the request reader could reject an incomplete request once
the target exceeded 8 KiB, but the event loop could still wait for more
bytes before handing it to the reader. The loop now checks the same target
limit on an incomplete parse. A fragmented-input test checks that it keeps
waiting one byte below and exactly at the limit, then marks the head ready
on the next byte. The reader maps this condition to 414.

The parser accepts up to 128 fields. Excess fields and heads over 32 KiB
map to 431. Malformed fields, duplicate Host, and conflicting message
framing map to 400; an unsupported HTTP version maps to 505. The parser
suite checks field-count boundaries, and the wire suite checks oversized
heads and targets, malformed requests and unsupported versions. The Zig
suite and all six E2E configurations passed on macOS arm64 and Linux arm64.

### HTTP/2 request execution cancellation

The elapsed-time and deadline effects share one cancellation path when their
owner reports that execution has ended. The response callback consumes its Roc
response before returning. The trailers callback borrows the fields and the
effect releases the list before cancelling. Cancellation drops any registered
decoder fallback before the fiber suspends for the last time.

The fiber test checks that closure records a client disconnect when no stop
reason is set, preserves a pending worker drain, and prevents a return to
application code in both cases. It also checks that a reused fiber starts
without the previous request's execution controls. The Zig suite and all four
HTTP/2 listener configurations passed on macOS arm64 and Linux arm64.

### HTTP/1 streaming waits

The stream guard calls the event loop's client-watch hooks directly. For a
timer or outbound socket wait, it registers the fiber and wait serial with
the connection. A disconnect or eligible drain removes the waiter before
waking it. On resumption the guard clears the registration under the same
connection lock. After a wait on the client socket, the guard attempts to
restore the connection's read watch. When the request hands the connection
back, the event loop restores the watch again and closes the connection if
that attempt fails. Heartbeat writes and end-of-stream framing still use
the request's session. The request owns the watch and session throughout
suspension, including when a different worker thread resumes the fiber.

The stream-limit tests check heartbeat delivery, recovery of the stream slot
after disconnect, and a second request on the connection after a stalled
write. The graceful-shutdown tests check that a drain ends opted-in streams
during a timer or outbound call and lets an unmarked download finish.

### Detached request heaps

On a request's first suspension, the host moves its live allocations into a
detached heap and advances the Roc thread's shared heap to the next generation.
These steps previously spanned two calls. A reset error could occur after the
allocations had moved, before the fiber's allocator had been redirected.
Detachment now checks the generation and obtains storage for the detached heap
before transferring ownership. Tracking mode also checks the persistent domain
before the transfer and checks the detached request's allocations on release.

The arena test exercises the last permitted transition and rejects detachment
at and immediately above the generation limit with allocations still live.
Tracking tests check that a missing persistent baseline or failure to allocate
the detached tracker leaves the original tracker and generation intact.
The cross-thread tracking test frees the original allocation and a
new allocation on the resuming thread. On cancellation the host abandons the
detached heap, which reclaims the remaining allocations.

### Worker shutdown notifications

The supervisor requests a drain on the first termination signal and an
immediate stop on the next. A worker also requests a drain when the supervisor
lifeline reaches EOF. Previously the request was encoded in a byte written
to a nonblocking pipe. A full pipe could drop a stop even though the acceptor
was about to wake for a drain.

The worker now records both requests in atomic flags. The first pending
request writes a wake byte. The acceptor empties the pipe before taking and
clearing the flags, so a later request can wake it again. A stop takes
precedence when both are pending. Interrupted reads and writes retry, and the
signal handler preserves the interrupted thread's errno.

A unit test fills the pipe before delivering stop and drain, checks both flags
and errno, and checks delivery again after consumption. The graceful-shutdown
suite exercises a second termination signal during a drain, outstanding
requests at the deadline, and workers losing their supervisor.

### Worker drain completion

At the worker drain deadline, the timer expires connections and then counts
the remaining slots before processing queued requests or taking over poller
work. Previously, the timer could close the last connection and then report
a timeout. The worker now uses the observed count to decide its exit status.
With zero connections it waits for queued access logs only until the existing
deadline and exits successfully. With connections remaining it reports that
count and exits with status 1. The acceptor also finishes an empty drain
after an ordinary event batch. A second termination signal still requests an
immediate stop.

The deadline test checks zero and one remaining connection immediately before,
at and after expiry. The graceful-shutdown suite checks the worker's exit
status and cut count for outstanding requests, and clean completion for
requests and streams that finish draining.

### Release publishing permissions

The release workflow runs on pushes to `main`. Version detection, the full
checks and the bundle build use a read-only repository token. Previously the
compiler setup and bundle build shared the publishing job's write permission.
The build now uploads the release archives, manifests and notes as a workflow
artifact. A separate job downloads it from the same run and creates the
release at the triggering commit. Only that job grants `contents: write`;
it runs without a source checkout.

### HTTP/2 transport spike archive

The spike build retries a stale nghttp2 archive, checks downloaded bytes
before caching them, and uses the verified bytes for source extraction.

### gRPC test proxy archive

The nginx test proxy build extracts the same bytes it checked against the
pinned SHA-256 digest on both cache hits and downloads.

### Protobuf compiler archive

The Protobuf generator setup ships in the source distribution and is also
used by the codegen and gRPC checks. On a cache hit it now extracts
`bin/protoc` from the same bytes it hashed. On a miss or a stale cache entry
it verifies the download against the platform pin before caching and
extracting it. Previously it reopened the cache path after verification.
Offline regression tests cover cache eviction after reading and rejection
of a download with the wrong hash before the installer writes either file.

### Roc fuzz runner archive

The router and Protobuf fuzz scripts previously checked a downloaded runner
archive while their Roc targets still selected the platform by URL. Both
scripts now extract the pinned roc-fuzz 0.7.0 archive after checking its
SHA-256. The staged targets build against that local platform. The runner
is a test dependency and is absent from the release bundles.

### Mbed TLS packaging trials

The standalone and host packaging trials copy the supplied Mbed TLS archive
into their new work directory using the host build's SHA-256 check. They
extract that copy, and the host trial passes it to the release build as
`-Dmbedtls-archive`. Previously the trials maintained a second digest and
reopened the caller's archive after verification.

### Cancellation during TCP pool acquisition

A request waiting for a TCP pool slot removes its waiter under the pool lock
before stopping. If the pool had already selected that waiter, the request
passes the notification to the next waiter. Previously every cancellation
woke the next waiter, even when all slots were still in use. The fiber test
covers both selected and unselected waiters for client disconnect and worker drain.

### HTTP/2 stream cleanup on disconnect

The connection owner closes each occupied stream entry using its existing
ticket. It releases the buffered input and deferred expiry response on close.
A running execution retains its slot until it finishes cleanup. The lease
table checks the ticket generation so a late close cannot affect a new
stream using the same slot. Disconnect previously resolved each ticket to a
stream ID and searched the lease table again during cleanup.

### Secret-derived TCP writes

The host joins expression outputs in one exact-size allocation. This avoids
releasing an unzeroed intermediate buffer when a later output requires more
space, and removes the final resize that could fail and leak the buffer.
The TCP integration test sends a prefix, the secret and a newline as three
outputs and checks the bytes received by the peer.

### File-backed secret loading

The host reads directly into a bounded scratch buffer and wipes it on
success, read failure, oversize input and table insertion failure. The
table owns the stored copy. The 4096-byte limit applies after removing
one line ending. Tests cover 4095, 4096 and 4097 payload bytes with no
line ending, LF, CR and CRLF.

### Request diagnostic log escaping

Debug and crash diagnostics first format the escaped message in a fixed
buffer. When the next byte or four-byte escape does not fit, the formatter
reports the shortfall immediately. A retry against the same remaining space
could never consume another byte. The stderr fallback continues to escape
long messages in chunks.

### Debug response header limits

HTTP/1 and HTTP/2 attach all captured debug entries when they fit the
remaining field and byte budgets. When entries are omitted, the host makes
room for the truncation header using the actual decimal count, including
entries displaced by that header. Previously it reserved a field and 20
digits even when all entries fit.

### Pending admin responses during worker startup and shutdown

A worker closes the admin connections inherited from the supervisor before
starting its application threads. Cleanup now also frees each pending
response in the worker's address space. The supervisor uses the same client
cleanup at shutdown and retains sole ownership of the Unix socket path.

### Admin HEAD responses

The supervisor computes Content-Length from the selected representation
before suppressing the body for HEAD. Wire checks cover live, ready,
draining, metrics and unknown paths.

### Supervisor lifeline on startup failure

The supervisor owns both lifeline pipe descriptors from creation until exit.
If close-on-exec setup or worker startup fails, returning the error releases
both ends. The startup-timeout fixture checks descriptor availability before
and after the failed run in the same supervisor process.

### Worker drain pipe ownership

If setup of the nonblocking wake pipe fails, the worker closes both ends
before returning the error. The supervisor watcher owns its separate
lifeline read descriptor and closes it on thread creation failure or when
the watcher returns. The supervisor-loss test checks both descriptor
closure and delivery of the drain request.

### Resolver notification pipe setup

A hostname lookup enters the resolver queue only after both notification
pipe descriptors have the close-on-exec flag. If either flag cannot be set
or request allocation fails, setup closes both ends. Timeout tests inspect
both flags while the resolver still owns the request.

### Accepted socket flags

HTTP and admin listeners only return accepted sockets with nonblocking I/O
and close-on-exec enabled. Linux sets both flags in `accept4`. On macOS,
failure to set either flag closes the new socket and leaves the listener
available. A loopback connection test checks both flags on the accepted end.

### Resolver request ownership

The caller keeps its request reference while waiting for a result and
removing a timed-out lookup from the queue. Removing a queued lookup
releases the queue's reference. If a worker already took the lookup,
the worker holds that reference through notification. Timeout and
completion tests exercise the same cleanup path as hostname resolution.

### Listener handoff report size

The supervisor requires one complete, fixed-size readiness report with
the listener descriptor. It checks the payload truncation flag as well
as the copied byte count, so an oversized datagram with a valid prefix
is rejected. The socket-pair test covers reports one byte short, exactly
the expected size, and one byte over.

### Static file range validation

File responses validate the explicit end of a byte range before comparing
its start with the file size. Positions accept decimal digits only, and
endpoint ordering also covers values larger than U64. A nonnumeric or reversed end yields the whole
representation even when the start reaches EOF. The file fixture checks the
status, body and absence of Content-Range on both HTTP/1 and HTTP/2.

### Static file modification dates

The file validator checks the separators, fixed-width decimal fields,
calendar date and weekday of an IMF-fixdate before comparing timestamps.
Years start at 1900. A seconds field of 60 requires the final minute of a UTC month.
The HTTP/1 and HTTP/2 file fixtures check that malformed validators leave the file body in the response.

### Static file entity tags

File responses compare the opaque quoted tags in If-None-Match across all
field lines. A wildcard is valid only by itself. A malformed list or an
unrelated quoted tag containing commas and an asterisk leaves the file body
in the response. The HTTP/1 and HTTP/2 fixtures check these cases and a
match in the second field line.

### Repeated static file preconditions

Static file responses ignore repeated If-Modified-Since fields when
deciding whether to return 304. Repeated If-Range fields disable range
processing. HTTP/1 and HTTP/2 tests cover duplicate dates and verify
that a matching If-None-Match still produces a 304 response.

### Repeated static file ranges

Static file responses apply a byte range only when exactly one Range field
is present. The HTTP/1 and HTTP/2 fixtures check that repeated fields yield
the whole representation even when the first range starts at EOF.

### Static file response cleanup

When the file response handler regains control after opening or sending a
file, it closes any remaining descriptor at a common point before returning
the response. If cancellation stops the fiber before it reaches that point,
the host closes any remaining descriptor during request teardown.

### Content coding across field lines

Dynamic gzip and precompressed files evaluate the complete Accept-Encoding
list. An explicit refusal in a later field overrides a wildcard, and a
supported coding can appear after the first field line.

### Reopening the original static file

Probing precompressed variants closes the original descriptor. The fallback
checks the reopened file before evaluating validators or starting a stream.
A missing file or directory yields 404, and other open failures yield 500.

### Unsatisfiable ranges on precompressed files

A 416 response reports the selected representation's size in Content-Range.
Roots configured for precompressed files also send Vary: Accept-Encoding
on this path. HTTP/1 and HTTP/2 tests check Brotli, gzip and an ordinary root.

### Static file media types

File responses look up the extension after the final dot in the filename.
The lookup uses the last slash and dot directly, avoiding repeated path
splits. Tests cover multiple suffixes, dotfiles and trailing delimiters.

### Content coding selection

The compression layer and static file handler check explicit codings and
wildcards without building a second list of matching entries. Tests cover
both orders of repeated explicit and wildcard entries with differing weights.

### Workflow checkout credentials

CI, full checks and release builds disable credential persistence for both
the project and pinned Roc source checkouts. Release publication authenticates
separately through the publishing step’s `GH_TOKEN`.

### Release check failure reporting

The local release runner logs subprocess launch errors for each job and
includes them in the final failure summary. A failed host build stops the
run early and points to the logs. The scheduler uses the recorded job
outcomes to determine whether the checks passed.

### Installing the Protobuf compiler

The code generator installer writes and marks the verified compiler executable
before replacing the installed path. Readers already using the previous binary
keep that file, and an interrupted write leaves the installed binary intact.
The installer copies the executable from the verified ZIP in 64 KiB chunks.

### Retrying code generator setup

If virtual environment creation leaves the interpreter in place without pip,
rerunning the distributed installer bootstraps pip using that interpreter.
The installer ignores the caller’s Python module search path when checking
for pip, bootstrapping it and installing the pinned dependency. The package
test exercises the retry before generating code from a schema.

### Platform source coverage in the compatibility manifest

Manifest validation and refresh require a nonempty array of nonempty source
glob strings and report the first glob that matches no files. If validation
fails, refresh exits before writing the manifest.

### Integration package size and compatibility inputs

The manifest checker enumerates each integration package once. It sums those
files for the expanded size, then includes the application and verification
inputs when computing the compatibility digest.

### Integration E2E applications

Each integration must list at least one E2E application before the checker
can refresh its compatibility digest. The coverage check then verifies that
the release test suite includes each listed application.

### Release archive checksums

Release packaging reads the platform, integration and Protobuf archives in
64 KiB chunks when computing their SHA-256 checksums for the release manifests.

### Changelog entry categories

The release checker requires each changelog entry in a version or Unreleased
section to follow a change category heading within that section.

### Roc compiler selection for release bundles

Release packaging resolves `ROC_BIN` before entering staging directories
and uses that compiler for the platform, integration and Protobuf bundles.
With no override it uses `roc` from `PATH`.

### Unreleased changelog section

The changelog check and release version check require `## Unreleased` as
the first section, including when its entries have moved into a release.
The release check counts dash-prefixed entries with up to three leading
spaces in both the Unreleased section and the newest release section.
It preserves fenced code examples in release notes and ignores their
contents when checking headings and entries.

### Protobuf source archive

The packager streams each source file into the tar archive and reads its
size from the same open descriptor for the tar header.

### Integration package size limits

Manifest checks, digest refreshes and release packaging require each
integration size limit to be a positive integer before comparing byte counts.
The release packager removes a newly created integration bundle if it exceeds
the limit. Release tests exercise both invalid limits and the exact byte boundary.

### Integration package identity

Manifest validation and refresh reject two integration names that resolve to
the same package root. The diagnostic identifies both entries.

### Integration manifest schema

Validation and refresh require a JSON object with integer schema version 2
before reading package paths or computing compatibility digests.

The checker reads each input in 64 KiB chunks when computing platform
and integration digests. Existing compatibility locks retain their values.

### Test server readiness deadline

The shared port reader applies one timeout to the full startup line, including
a partial line from a stalled server. Later stdout lines remain available to
the test. The layered application and CRUD checks use the same reader.
The HTTP/2 wire checks apply a five-second deadline to each port line
and to the marker that confirms socket output is blocked. The gRPC probe,
unary, wire and streaming checks allow 30 seconds for the full endpoint line.
The Unix listener checks apply a 15-second deadline to the socket path line,
including on restart and at the supported path length limit. The TLS host
checks allow 15 seconds for the inherited Unix endpoint and five seconds
for each worker result reported by the packaging trial. The isolated TLS
probe checks allow five seconds per status line on stdout or stderr.

## Closeout review

Codex reviewed the runtime and distribution delta from `v0.5.0` to
`856ce209fd16e24b41f4d2ee24bb0b07de0c087b` on December 10, 2026.
The four review rows below have dispositions. No new blocking defect or
confirmed minor fix was identified in this pass. The final verification
result is tracked separately below.

### Request and connection lifetime

| Changed effect under `platform/host/effect/` | Ownership and failure disposition |
|---|---|
| `file.zig`, `secret.zig` | Synchronous reads close their descriptors, bound the bytes read and release the path or scratch storage on return. There is no suspended callback for these reads. The evaluator rejects output marked as exposing the secret for a Roc result; a derived TCP write consumes that output in the host. See [secret loading](#file-backed-secret-loading) and the file/secret contract tests. |
| `files.zig`, `compress.zig` | Blocking jobs finish borrowing inputs before the fiber processes its stop. File open transfers the descriptor into request-owned storage, which teardown can close. Chunk reads stop between writes. Compression releases both the Roc reference and owned output before abandoning the stack. See [file-open cancellation](#file-open-cancellation), [compression input ownership](#compression-input-ownership) and their persistent-input regression tests. |
| `tcp.zig` | A cancelled waiter unlinks under the pool lock. A leased connection is returned by its owner or closed on failure or teardown. The inner derived-write function wipes and frees its buffer before its caller checks for cancellation. See [TCP lease handles](#tcp-lease-handle-limits) and [pool cancellation](#cancellation-during-tcp-pool-acquisition). |
| `request_execution.zig` | The decode fallback is either released on setup failure or retained on the execution and cleared on disposal. Closed execution controls stop the current fiber. Running HTTP/2 executions keep their lease through cleanup. See [execution cancellation](#http2-request-execution-cancellation), [detached heaps](#detached-request-heaps) and the execution-control tests. |

The [wait registry](#wait-registration-and-blocking-completion) and
[drain tests](#worker-drain-completion) exercise the common wakeup and shutdown
paths used by these effects. The allocator and scheduler results above include
Linux coverage.

### Listener and handler boundaries

| Entry points | Contract and evidence |
|---|---|
| HTTP/1 and HTTP/2 admission | The HTTP/1 reader and recovery path enforce head, decoded body and drain bounds. HTTP/2 input accounts for headers, body and connection capacity. Reset and expiry release the input while running executions retain their cleanup slot. See [HTTP/1 recovery](#http1-unread-chunked-bodies), the accounting tests in `platform/host/http2/input.zig`, and the reset and allocation-failure tests in `streams.zig` and `engine.zig`. |
| Files and compression | The file root controls path selection. Range errors, variant reopening, HEAD, and compression negotiation have wire checks in `tests/files` and `tests/compression`. The normal response and cancellation paths release the held file and compression storage. See [file cleanup](#static-file-response-cleanup) and [encoding selection](#content-coding-selection). |
| Secrets, admin and diagnostics | The file secret limit is 4096 bytes after one line ending. The admin endpoint requires explicit configuration. The access log omits request bodies and headers and JSON-escapes its string fields. The diagnostic writer separately escapes control bytes in application text. Compare [observability](../guides/observability.md) with `tests/file-secret`, `tests/observability`, `tests/debug` and the [admin cleanup checks](#pending-admin-responses-during-worker-startup-and-shutdown). |
| TLS | `Server.Tls` defaults to a 5000 ms handshake timeout and 64 pending handshakes per worker. The server passes those values to admission. `tests/inbound-tls/verify-host.py` exercises invalid settings, slot reuse, disconnect, deadline and shutdown against the [deployment contract](../guides/deployment.md#inbound-tls). |

### Public Roc and package contracts

- `Router`, `Pipeline`, `Reply`, `Respond` and `main` now carry the route
  separately from the reply. The two removed Reply methods and the changed
  `AfterHandler` route-label behavior are declared in the
  [changelog](../../CHANGELOG.md#unreleased). No tracked Roc source calls
  the removed methods. The plain-response path excludes writers, files and
  compressed replies. Router, middleware, replies and observability tests
  exercise dispatch, error responses and labels.
- `Compression`, `ContentCoding` and `FileReply` share the field-selection
  and file contracts recorded above. `Secret` and `Tcp` clarify the secret
  length boundary and the existing `TcpBusy` error. Their effect signatures
  are unchanged. See the file/secret, TCP and compression suites.
- The integration source delta is confined to the compatibility manifest,
  gRPC distribution guide and example requirements. Package identity,
  manifest, release bundle and gRPC example checks cover those consumers.
  Top-level examples and supporting libraries have no source changes in the
  delta. Their exercised consumers are included in the release suite; a
  fresh line-by-line review of unchanged example and library bodies is
  excluded from this release-delta review.

### Native dependencies and release permissions

- `build.zig` and `tools/archive-host.sh` put nghttp2 protocol code and the
  Mbed TLS, X.509 and TF-PSA-Crypto archives into the host. nghttp2 is
  pinned to 1.71.0 by tag and Zig content hash. The five entries in the
  [upstream advisory feed](https://github.com/nghttp2/nghttp2/security/advisories)
  have upper affected bounds below that pin (the newest affects through
  1.68.0). The host excludes the nghttp2 applications.
- The pinned SHA-256 identifies Mbed TLS 4.1.2 with TF-PSA-Crypto 1.1.2.
  The build disables the TLS client and certificate creation/writing, and
  retains the server and certificate parser. The 22 CVEs in the
  [4.1.2 security release](https://github.com/Mbed-TLS/mbedtls/releases/tag/mbedtls-4.1.2)
  are addressed on this maintenance branch. For example, the
  [TLS 1.3 resource-leak advisory](https://mbed-tls.readthedocs.io/en/latest/security-advisories/mbedtls-security-advisory-2026-11-tls13-transform-resource-leak/)
  explicitly lists 4.1.2 as unaffected. Outbound TLS uses the pinned Zig
  standard library. The OpenSSL probe and the nginx interoperability proxy
  are test tools.
- The Linux bundle includes Zig 0.17.1's musl startup object and libc.a
  (source version header 1.2.5). No references to iconv, crypt or regcomp
  were found in the roxum platform sources or the inspected arm64musl host
  archive's undefined symbols. This excludes those paths for the stock
  host; custom native code linked by an application needs its own review.
  See the [regcomp advisory](https://www.openwall.com/lists/musl/2026/10/21/1)
  and the [iconv advisory](https://www.cve.org/CVERecord?id=CVE-2026-6042).
  The resolver does call getaddrinfo. Operators must use a kernel with the fix for the
  [Linux resolver advisory](https://openwall.com/lists/musl/2026/12/06/7).
  If a future advisory affects musl code linked into the host, the platform
  maintainers must review the Zig toolchain pin and rebuild affected bundles.
- The release build uses a read-only token. The publish job alone consumes
  the build artifact with release write access. The separately scoped
  Dependabot auto-merge job reads its policy from develop, checks the bot
  author and disables checkout credential persistence. The workflow lock
  records resolved action commits. The push
  [dependency checks](https://github.com/KouYuume/roxum/actions/runs/48514488210)
  passed for the candidate, including all three Cargo projects. The
  repository reported zero open Dependabot alerts at review time.

### Candidate verification

The local arm64mac pass record for all 665 jobs matches the candidate's
tree `683bed5919b31e01f6064432d93e6a5b9bd3d60e`.
On the same commit, a clean source export in the local arm64 Linux
container passed six `python3 tools/check.py --only` groups (74 jobs):
`test-abi`, `test-admission`, `test-graceful-shutdown`, `test-inbound-tls`,
`test-file-secret` and `test-compression`. These cover the native ABI, Linux
event loop, worker teardown, TLS and the changed resource owners.
The [full-check workflow](https://github.com/KouYuume/roxum/actions/runs/48517622559)
passed on the candidate SHA. The macOS job passed its additional ownership,
package, differential and fuzz checks. The x64musl job passed all 666
release-check jobs. This completes the hardening gate for this revision.

If a later candidate changes executable inputs, review its delta and run
the applicable checks on that revision. Collect any confirmed minor fixes
in one PR. A new reachable security violation, memory corruption or
unbounded resource loss reopens the relevant row. The separate
[performance gate](performance-0.6.md) remains pending for January 2027.

## Follow-up review on December 14, 2026

Codex reviewed the changes from `856ce20` through develop commit
`6b7c4ad938224143fd2ed5e85464014742c23e84` and the paths they call.
The earlier inventory remains the basis for unchanged subsystems.
All eight findings reported against `3831b31` have merged fixes.

| Finding | Verified contract | Regression coverage |
|---|---|---|
| P1 · Outbound TLS (#229) | A close-delimited response requires a clean TLS shutdown. A truncated stream reports a read failure. | `tests/tcp` and `tests/http-client` cover shutdown with and without a close notification. |
| P1 · Secret headers (#230) | The host validates the stored bytes before connection and returns only the validation status to Roc. | `platform/host/effect/secret.zig` and `tests/http-client` |
| P1 · Concatenated gzip (#231) | Each member has its own history and checksum. All members share the output limit. | `platform/host/gzip.zig` and `tests/input` cover complete output and the cumulative size boundary. |
| P2 · Content codings (#232) | Repeated fields and comma lists decode in reverse order. An unknown coding preserves the original body and headers. | `tests/http-client` checks stacked codings, size limits and framing metadata. |
| P2 · File revalidation (#240) | Weak tags include subsecond modification and change times. The server ignores `Range` when `If-Range` is present. | `platform/FileReply.roc` and `tests/files` cover same-second replacement, stale tags and ranges. |
| P2 · Media parameters (#241) | MediaType and Extract share the byte parser. Quoted semicolons are valid and unquoted spaces inside values are invalid. | Roc module tests, negative literals and `tests/replies` |
| P3 · Startup cleanup (#242) | A failed route copy frees the initialized prefix and the table. | The allocation-failure test in `platform/host/bridge/model.zig` exercises each allocation. |
| P3 · ASCII conversion (#243) | Compression, ContentCoding, FileReply, Extract, MultipartBody and Respond use Roc's ASCII operations. | Module tests and the compression, files, input and replies groups |

### Other changes reviewed

- For #216–218, checked typed model teardown, the HTTP/2 writer's held
  input on cancellation and file lookup relative to the open macOS root.
  The config, ABI, writer cancellation and file tests passed.
- For #219–226, checked Vary on 304, range units, pre-epoch timestamps,
  media type line breaks, single Content-Type selection and response body
  construction against the file, compression, input and reply tests.
- For #227–228, all four scheduler tests passed, including rejection of
  empty step names and nonpositive worker counts.
- For #233–239, checked redirect header removal, Accept-Encoding selection,
  connection reuse, relative references, status codes, decimal ports and
  IPv6 authorities against the HTTP client package and wire tests.

### Verification and remaining scope

Both runs used tree `d9b77cb2d11107fe75cea899c08e7f419f60921d`,
Roc 0.1.0-RC2, Zig 0.17.1 and Python 3.13 with `ROC_SRC` set.
Both passed toolchain and glue checks and exercised speed, dev and
interpreter with arena and tracking where configured.

| Target | Release checks | Additional evidence |
|---|---|---|
| arm64mac | `python3 tools/check.py` passed all 672 jobs | Hosted U8 ABI, execution-model contracts, pinned httparse fixtures, axum comparison and Caddy passed separately. All seven differences in 70 axum requests were expected. |
| arm64musl | `python3 tools/check.py --jobs 3` passed all 671 jobs in an isolated Docker checkout | Includes ThreadSanitizer. The runner omits the Roc router and Protobuf fuzz jobs on this target. Both ran on arm64mac. |

[CI](https://github.com/KouYuume/roxum/actions/runs/49259058900) and
[dependency checks](https://github.com/KouYuume/roxum/actions/runs/49259059018)
passed on the same commit. The repository reported zero open Dependabot
alerts at review time.

The follow-up found no additional blocker in the reviewed changes. File
tags remain weak because equal sizes and identical modification and change
timestamps can collide. Revisit the validator design if applications need
content identity under those conditions.

## Verification on December 16, 2026

Codex checked the merged fixes through develop commit
`7cee838f14418c96766009b8734728a7711f8417`. The previous review covers
unchanged subsystems. Performance remains a separate decision.

### Merged fixes since the December 14 review

| Changes | Behavior covered by regression tests |
|---|---|
| Queue and worker lifetime (#245–247) | Queue expiry preserves unique jobs and request counts across allocation failure. An acceptor wait failure exits with shared state live. TCP pool waiters receive releases across stream heartbeats. |
| Response and file handling (#248, #249, #252, #254) | HTTP/2 streams and files avoid dynamic gzip. Media types reject trailing spaces and tabs. File responses use the selected file's validators. Negotiation avoids duplicate `Accept-Encoding` entries in `Vary`. |
| Compressed bodies (#253, #255) | The HTTP client rejects missing compressed frames where a body is expected. Request decompression returns 400 for missing Zstandard input and accepts a complete frame with empty output. |
| Multipart input (#250, #251, #256) | Splitting the header terminator preserves the byte limit. Both readers check parameters and closing lines. A parse failure at end of input calls the streaming upload's `abort!` once with its last state. |
| Compression negotiation (#257) | On both protocols, eligible responses return an empty 406 when gzip is unavailable or refused and the client rejects identity. Negotiated file errors retain `Vary` and omit file validators on 406 and 416. |

The compression review retained one low-priority observation. `FileReply`
reads `Range` for file selection and `Compression.plan` checks its presence
again. Both treat repeated fields as present. The platform maintainers
can consolidate these checks when changing the writer planning API.
The duplicate scan does not change the selected representation.

### Evidence for the merged tree

Both local runs used tree `4384a674130e5dcc0d468ad1b2f4cb920f287c60`,
Roc 0.1.0-RC2, Zig 0.17.1 and Python 3.13 with `ROC_SRC` set. The toolchain
and generated glue checks passed. The input, HTTP client, compression and
file groups passed on speed, dev and interpreter with arena and tracking.

| Target | Evidence |
|---|---|
| arm64mac | `python3 tools/check.py` passed 673 jobs on `34b3f99`, whose tree matches `7cee838`. This includes the router and Protobuf fuzz jobs. |
| arm64musl | `tools/release-check.sh --jobs 3` passed 672 jobs on `7cee838` in an isolated Docker checkout. This includes ThreadSanitizer and excludes the two Roc fuzz jobs. |
| x64musl | [Linux release checks](https://github.com/KouYuume/roxum/actions/runs/49719098153/job/153158021547) passed all 674 jobs on `7cee838`, including toolchain, glue and ThreadSanitizer checks. The runner recorded tree `4384a674130e`. |

On macOS, the hosted U8 ABI, execution-model contracts and Caddy 2.8.4
checks passed separately on the merge. The HTTP comparisons verified 21
pinned httparse outcomes and 5,974 generated mutations. All seven differences
across 70 axum requests were expected.

[Full checks](https://github.com/KouYuume/roxum/actions/runs/49719098153)
passed both the macOS and Linux jobs on `7cee838`.
[Fast CI](https://github.com/KouYuume/roxum/actions/runs/49707691605) and
[dependency checks](https://github.com/KouYuume/roxum/actions/runs/49707691974)
also passed on this commit.

The reviewed fixes and verification results meet the
[non-performance review criteria](hardening-0.6.md#5-triage-verify-and-decide)
for `7cee838`. No release blocker remains in the reviewed scope.
Recheck subsequent code changes before applying this conclusion to another candidate.

## Verification on December 19, 2026

The [changes since the December 16 review](https://github.com/KouYuume/roxum/compare/7cee838...13996e7)
include the first round of fixes in #259–#270 and twelve follow-ups to
`428313c` in #271–#282. The follow-ups cover HTTP/1 response handling,
HTTP client range responses and pool limits, route generation and matching,
and the build and integration checks.

The merge at `13996e7` has tree `ee7c970c08463b64b0f90704cd0ebff825f09ebe`.
Local checks used Roc 0.1.0-RC2, Zig 0.17.1 and Python 3.13.15 with `ROC_SRC` set.

| Target | Evidence |
|---|---|
| arm64mac | `python3 tools/check.py` passed 668 jobs on `eb6382f`, whose tree matches the merge. The hosted U8 ABI and Caddy 2.8.4 checks also passed on the merge. |
| arm64musl | `tools/release-check.sh --jobs 3` passed 667 jobs on `13996e7` in an isolated Docker checkout. This included ThreadSanitizer. The router and Protobuf fuzz jobs ran only on arm64mac. |
| x64musl | Full release checks remain unverified on `13996e7`. The December 16 run predates these fixes. |

On arm64mac, the execution-model contracts passed and all 21 pinned
httparse outcomes matched. The axum comparison found seven expected
differences in 70 requests. The generated httparse mutations were not rerun.

[Fast CI](https://github.com/KouYuume/roxum/actions/runs/50438882343) and
[dependency checks](https://github.com/KouYuume/roxum/actions/runs/50438882339)
passed on `13996e7`.

### Intermittent gRPC Echo failure

In one run of [#264](https://github.com/KouYuume/roxum/pull/264), the client
received no Echo trailers after a stream reset through the Unix socket proxy.
On arm64mac,
all ten repetitions of [the pressure and cancellation check](../../tests/grpc-streaming/pressure.py)
passed on the merged tree with the tracking allocator and interpreter.
The cause remains unknown. If it recurs, the gRPC maintainers should capture
the Echo status, whether the worker is still running and the proxy diagnostics
from the same trial.

## File compression follow-up on December 22, 2026

`FileReply` now passes the presence of `Range` to `Compression.plan` so
the compression layer no longer searches the request headers for it.
Repeated or malformed fields still disable dynamic gzip for files.
A handler that ignores the range and writes a whole stream can still
use gzip on HTTP/1.

The compression tests passed on arm64mac and arm64musl with both
allocators on speed, dev and interpreter.

## Verification follow-up on December 23, 2026

The review of `ce96508` found gaps in the acceptance checks. A response
with duplicate gRPC status fields could pass, and an Echo or a concurrency
probe could report success after the deadline. A fixture that finished
before disconnect still passed the cancellation check. The ninth-key
check accepted an unrelated crash, and the missing-root check could leave
a child running after a timeout.

The [gRPC tests](../../tests/grpc-streaming/test_recovery.py) check HTTP
status, terminal status multiplicity and the time of the last observation.
The [concurrency fixture](../../integrations/roxum-concurrency-limit/example/verify.py)
checks the ninth-key crash diagnostic and retries only a temporary 503.
The [stream check](../../tests/stream-limit/verify.py) requires the slot
to be occupied before disconnect and available afterwards on the same worker.
The [startup tests](../../tests/support/test_server_startup.py) cover
unexpected port publication and child cleanup.

On arm64mac, the file, stream-limit, concurrency-limit and gRPC streaming
checks passed across speed, dev and interpreter with arena and tracking.
The interrupted-write checks also passed against existing binaries in
those six configurations. The unit suite, generated glue check, semantic
ABI checks and platform package checks (m9p1–3) passed. Negative controls
confirmed that an early stream completion and an unrelated crash now fail
the checks. On arm64musl, the dev stream-limit and concurrency-limit fixtures,
startup unit tests and semantic ABI checks passed. The ABI checks covered
all three backends. The [release gate](hardening-0.6.md#5-triage-verify-and-decide)
still requires full checks on the final candidate for arm64mac, arm64musl
and x64musl.

### Retry and recovery checks

A loopback upstream served the first GET on each new connection and closed
the connection on the first read of the next request. With a separately
written header, 12 of 900 calls on arm64mac returned `HttpClientClosed`
without opening a new connection on `503fbfc`. Repeating the experiment
with the [retry decision](../../integrations/roxum-http-client/package/HttpClient.roc)
applied across writes completed all 900 calls. Both runs used 150 calls per
backend and allocator combination. The outcome depends on when the close
becomes visible. The counts describe this fixture only.

The [HTTP/2 probes](../../tests/http2-listener/permit.py) require the expected
response body and a complete observation before the recovery deadline.
Only a 429 with the busy response allows another attempt. Negative controls
on arm64mac rejected completion after 3.1 seconds against a 3-second limit,
a changed body and an unexpected 500. The HTTP/1 checks rejected an
immediate EOF or 503 before a stream started, a late run of quick replies
and a file server that closed the connection after every response.

The upload and file checks require positive resident memory observations.
The upload fixture samples at 8 MiB intervals during the 64 MiB transfer.
These observations check growth during transfer. The tracking allocator
separately checks request cleanup.

The [PostgreSQL compatibility inputs](../../integrations/compatibility.json)
include the TOML file embedded by the example. The manifest failure matrix
checks that omitting it invalidates the recorded digest. Release and
manifest version checks require canonical ASCII decimal components.

### Link generation and recovery checks

On arm64mac, a nested `author.id` could replace the top-level `id` in
`Path.url` on all three backends. The [link tests](../../platform/Path.roc)
now require the error to name the outer field. The same backends preserved
the values of 24 scalar inputs through link generation and route matching.
The [compression tests](../../tests/compression/verify.py) distinguish gRPC
from media types that merely share its prefix. The
[routing guide](../guides/routing.md#testing-route-responses) explains when
to test content coding with a listener.

On arm64mac with tracking and dev, the [gRPC checks](../../tests/grpc-streaming/README.md)
rejected a process snapshot missing the worker even with positive supervisor
RSS, and a Chat acknowledgement held at the client for 21 seconds. The
[stream limit check](../../tests/stream-limit/verify.py) rejected a simulated
worker replacement after disconnect. The [HTTP/1 checks](../../tests/e2e/slow_reader_test.py)
require a complete recovery response and an access log entry confirming each
interrupted stream.

The [Protobuf distribution](../../tools/protobuf_distribution.py) shares the
core version grammar. The [release tests](../../tests/release/test_release_version.py)
cover entries outside the changelog sections and hidden entries in HTML
comments. The [runner](../../tools/check.py) lists and accepts `--only fuzz-router`
on the two targets supported by the router campaign.

The HTTP/1 reader, expectation check and event loop share the body framing
decision. The framing and chunked parsers share the ASCII matching helper.
The reader no longer re-exports an unused framing alias or forwards a
deadline through a separate method.

## Local release checks on December 23, 2026

The large response and pipelined echo checks require a single expected
Content-Length and no Transfer-Encoding. Regression cases cover missing,
duplicate and conflicting lengths and mixed framing. The release tests
check both the newest release and Unreleased for quoted comments, empty
links, line breaks and single-line link definitions without change text.

The Protobuf generator shares the schema validation helper and passes the
computed message paths to service generation. A recursive message with all
four RPC modes produced byte-identical plugin responses before and after
the change, with one layout calculation instead of two.

The first arm64mac run at `35da078` detected a stale gRPC compatibility
lock. The busy-thread admission check also measured 259 ms against a 250 ms
limit in arena-speed. The arm64musl run was stopped to refresh the lock.
Both full runs passed at `41617e9` (tree `b07ae815c82f`) with the original
time limit, pinned Roc source, Zig 0.17.1 and Python 3.13.15.

| Target | Local evidence |
|---|---|
| arm64mac | All 679 jobs passed with `python3 tools/check.py`. |
| arm64musl | All 678 jobs passed with `tools/release-check.sh --jobs 3` in Docker. |
| x64musl | At `35da078`, toolchain and glue checks passed, then Rosetta reported `bss_size overflow` during `zig build host`. The same error occurred with `zig build --help` outside the checkout. At `41617e9`, the E2E recovery unit tests, manifest suite and Protobuf code generation checks passed under x86_64 emulation. Full release checks still require a working x86_64 Linux environment. |

## Follow-up on December 25, 2026

The [full checks](https://github.com/KouYuume/roxum/actions/runs/51751104313)
passed on x64musl and arm64mac at `25827c52`. The local arm64musl run passed
all 678 jobs at that revision. Local arm64mac checks passed all 679 jobs
on the tree of `d6ba7af5`. The intervening changes affected E2E recovery
and release validation.

The follow-up covers malformed byte ranges, SSE sequence rollover, HTTP
content coding in gRPC, and shared media type and protocol error handling.
The extractor guide lists the supported numeric types. Regression checks
cover allocator marker counts, response completion during shutdown, socket
reuse, empty changelog entries and stale generated test modules.

The full runs above predate these fixes. Record full results for the same
candidate tree across all three targets before closing the review.

## Follow-up on December 26, 2026

The source compatibility check now calls `is_ok` and `is_err` on the
unannotated route returned by `Router.dispatch_with_route!`. The guide
application compiles and passes initialization with the explicit `Try` result.
The [versioning procedure](../design/versioning.md) records the limits of
RC2's whole-platform API comparison.

The greeting example reserves room for the added text and Protobuf length.
Boundary calls passed on arm64mac with dev and speed in both allocator modes.
The Watch deadline check now requires the server's trailers with a shorter,
absent or longer client timeout. The rate limit and shutdown checks count
completed requests in both allocator modes. Tests cover saturation of a rate
counter and release entries consisting only of invisible text or line breaks.

Host response dispatch classifies the body and innermost compression options
in one walk. The existing `Reply` inspection methods remain available to
callers. HTTP/1 trailer values use the same validation before and after
leading whitespace. The file effect imports its implementation directly.
Removing the unused host re-export preserved the host test inventory.
The focused compression, chunked decoding and host tests passed on arm64mac.

These focused results do not replace full checks of the same candidate tree.

## Follow-up on December 28, 2026

The macOS release checks passed 680 jobs on the tree of `279929a3`.
The last confirmed arm64musl run passed 679 jobs on `ea8e0b88`.
The [x64musl run](https://github.com/KouYuume/roxum/actions/runs/51751104313)
covered `25827c52`. All three runs predate the following changes.

- Unknown-length HTTP/2 writers were charged for a discarded Content-Length.
  The listener tests cover the 64-field and 16 KiB limits and the former
  47-byte shortfall.
- The PostgreSQL example checks balances after rejected transfers. A nested
  callback that ignores a SQL failure rolls back to its savepoint before
  returning an error. Duplicate result names and finite-to-infinite F32
  conversions have decoder tests.
- The local verification rules cover the documented initializer sources.
  Release checks distinguish HTML text from release headings, and the guide
  and packaged HTTP applications must exit successfully after serving.
- The host keeps test-only imports private and shares the trailer borrowing
  logic between response completion and expiry registration.

Record full results for the same candidate across all three targets before
closing the review. The intermittent Echo failure discussed above did not
recur in ten Unix proxy trials on `279929a3` with tracking and the interpreter.
