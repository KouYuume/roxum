# Execution and ownership

## Application model

`roc_init` transfers an owned `Box(Model)` to the host. Before each request the host retains the box through generated glue. `roc_handle` consumes that reference and dispatches the request in Roc. The host owns the returned response through encoding, sending and cleanup.

When the host explicitly drops the root, it transfers its reference to `roc_release_model`. This happens when `--check-init` succeeds, when the host rejects the options returned by `roc_init`, and when the owning Roc thread unwinds before sharing the model. Roc uses the concrete model layout to release the box and its fields.

If Roc initialization fails, the Roc thread finishes cleanup before reporting failure to the acceptor. Once it reports success, it may still need the startup synchronization state to receive the handoff and the original allocator environment to start other Roc threads. From that point, an acceptor startup failure, a fatal serving error or the end of a drain terminates the worker with the owning frames still live. The OS reclaims its memory.

Use generated glue for retains and typed Roc code for model release. Never implement Roc reference counts by hand.

## Allocation domains

Persistent allocations outlive requests; request allocations last until their values are released or the request is cleaned up. The allocation prefix stores size and domain/generation metadata immediately before the user pointer. Its size is `max(alignment, 2 * sizeof(usize))`; padding precedes the metadata at larger alignments.

For a bounded decoder allocation, the size word also marks the block as
decoder-owned and the metadata word points to the message heap, which carries
the request generation. At a given alignment, ordinary and decoder-owned blocks have
the same prefix size. A request fiber retains its message heaps across suspension. Closing
a decode scope releases an empty heap immediately. Otherwise its last free
releases the heap, and request teardown reclaims any remaining heaps.

`RequestExecution.decode_bytes_with_response!` gives the host a finite HTTP/2
response before the pure callback runs. On an allocation failure inside the
callback the host leaves the decode scope, submits that response if output
has not started, and abandons the fiber. The host releases the failed message heap before sending the fallback. A normal return drops the fallback. A codec crash and
an expired or closed stream retain their existing termination behavior.

`decode_bytes_with_completion!` registers remaining output bytes and trailers
for a streamed response. The request fiber retains both across writer waits,
then releases them on completion or cancellation. Only storage from before
the failed callback can be referenced by the completion.

Only allocation chooses a domain from the active context. Reallocation and deallocation use the pointer's recorded domain, never the current execution phase. Reallocation preserves domain and generation. A stale request generation detects use after reset. Contract tests exercise power-of-two alignments 1, 2, 4, 8, 16, and 32.

The production request allocator reuses freed capacity. Small values up to 1 KiB with alignment at most 16 use slabs. An emptied slab, or one still holding values at reset, stays laid out as its size class's spare when the class has none; other empty slabs return their pages to the block cache. Spare pages count against the same cache limit. Larger allocations use page-rounded blocks. Blocks above the cache size or alignment limits return directly to the backing allocator. Reset releases remaining live allocations and advances the generation; deinit releases caches as well. A cloned worker starts with an independent empty cache.

Streaming cleanup must not retain all previously transmitted chunks. Detaching a request transfers its live allocations, including slabs that contain live values. Tracking mode additionally checks real frees, canaries, and live counts.

## Request-local state

The allocator ABI cannot accept an additional request argument. On a request fiber, allocation context, body tokens, writer capabilities, and debug labels belong to `fiber.Locals`. The current fiber is recovered from the stack location. Thread-local fallback state is for execution outside a fiber, such as initialization.

A suspended fiber can resume on another thread. Do not cache a thread-local address across a yielding effect: the resumed request could otherwise access its former thread's state. Request-local state must remain valid through response cleanup. Do not expose this implementation mechanism as implicit application state; pass transaction and resource capabilities explicitly.

## Scheduling and connection ownership

A supervisor retains the listening socket and restarts workers; accepted connections belong to workers. TCP and filesystem Unix listeners use the same descriptor handoff. A worker that creates a Unix listener transfers its path and filesystem identity with the descriptor; subsequent workers reuse it. The supervisor removes the owned pathname after shutdown, only if its identity still matches. Existing paths are never removed to make binding succeed. The operator controls the parent directory and handles stale paths after an interrupted ownership transfer or a killed supervisor. A worker shares a poller, connection table, wait registry, and work queues across its threads. The acceptance thread handles admission, deadlines, and shutdown without invoking Roc. Roc threads process requests and ready fibers.

Connection locks protect event processing and completion. Queued requests carry
an immutable connection slot, connection generation, per-slot dispatch sequence,
and queue timestamp. A Roc thread validates and claims that identity under the
connection lock before admission or request execution; duplicate and stale jobs
are discarded. Completion and failure paths validate the identity under the same
lock before changing connection state. The sequence advances for each request,
including keep-alive requests, survives connection-slot reuse, and never wraps:
exhaustion closes the connection instead of issuing an older identity.

Queue expiry reads the job's immutable timestamp, without looking up mutable
connection state while holding a queue lock. After removal, it validates the
identity and unclaimed state under the connection lock before rejecting a request.
This avoids queue-to-connection lock ordering against dispatch's
connection-to-queue order. HTTP/1 keeps a claimed connection slot pinned until
completion. HTTP/2 dispatch additionally carries a stream lease; the connection
slot stays pinned until every queued/running lease has finished cleanup.
While a request is dispatched, its handler does not hold the connection lock. A request starts with the shared request heap; its first suspension detaches live allocations into its own heap so the shared heap can serve another request.

When no idle thread holds the poller, a Roc thread checks it before each job if its own queue is empty. With a backlog it checks the monotonic clock between jobs and polls once one millisecond or 64 jobs have elapsed since its last poll. A running job can take longer than a millisecond. An idle thread holding the poller receives events in the meantime.

Initialize Roc on one thread before creating the remaining Roc threads. The compiler runtime's lazy process-wide initialization must not race. Fiber switching uses host register-save routines. Socket waits use one-shot poller registration; timeout and readiness compete to resume a wait exactly once. DNS resolution runs on dedicated threads, with the request fiber waiting on a pipe under a deadline.

## Failure and shutdown

A Roc crash on a request fiber abandons that fiber, releases its heap, and closes borrowed TCP resources. On HTTP/1 the host sends 500 if the response head is still pending, then closes the connection.
On HTTP/2 it resets the affected stream. Other requests in the worker continue.

A crash outside a request fiber, host panic, or stack overflow terminates the worker. All of that worker's connections are lost; the supervisor can restart it. Stack overflow is fatal because host or libc code may hold locks.

The event loop owns final connection closure. Lingering close shuts down writes and drains unread input under bounded byte/time limits to reduce resets that could discard the response. This differs from unread-body cleanup for keep-alive, which only skips data already buffered.

See [streaming lifecycle](streaming.md) for response cancellation and [deployment](../guides/deployment.md) for limits and draining. Validation includes `zig build test-contract`, `zig build test-tcp`, and Linux `zig build test-tsan`, as well as E2E tests across backends and allocator modes.

## Request metadata conversion

The request bridge shares one Roc-value builder between HTTP/1 parsed spans and
borrowed transport metadata. The transport validates method, header, and request-target wire syntax (including
control characters, fragments, and percent escapes) and supplies the request version; the builder checks target/path policy, normalizes
header names, and copies metadata into Roc-owned storage. Allocation failure
releases partially built values and the shared byte backing. Input slices need
only remain valid until conversion returns.

The metadata entry accepts origin-form or asterisk targets and finite body bytes.
`Http.Version.Http20` represents HTTP/2 in the public metadata type. The entry
has a separate HTTP/2 adapter for initial field sections, described in
[the engine contract](http2-engine.md#request-metadata-mapping). Neither entry
installs an HTTP/2 body reader by itself. The production metadata adapter copies
initial fields and attaches a request-scoped body token. The shared worker scheduler
runs routing and metadata stages before EOF; body effects copy available input
chunks under the connection lock and suspend while the bounded queue is empty.
Whole-body assembly stays in the Roc pipeline; streaming handlers process each
chunk as it arrives.

Code that exhaustively matches `Http.Version` must also handle `Http20`. Build
Roc platform sources and host archives together after this enum extension;
regenerated glue defines the shared tag representation. The metadata value does
not select a listener protocol; `Server.ListenOptions.protocol` does that.
