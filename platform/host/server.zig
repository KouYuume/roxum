const tls = @import("inbound_tls/handshake.zig");
const std = @import("std");
const allocator_context = @import("allocator/context.zig");
const host_allocator_module = @import("allocator/host_allocator.zig");
const bridge = @import("bridge.zig");
const abi = @import("roc_platform_abi.zig");
const body_effect = @import("effect/body.zig");
const MemoryLimit = @import("bridge/model.zig").MemoryLimit;
const connection = @import("connection.zig");
const diagnostics = @import("diagnostics.zig");
const event_loop = @import("event_loop.zig");
const net = @import("net.zig");
const poller_backend = @import("net/poller.zig");
const work_queue = @import("work_queue.zig");
const sync = @import("sync.zig");
const runtime = @import("runtime.zig");
const request_debug = @import("request_debug.zig");
const supervisor = @import("supervisor.zig");
const stdio = @import("stdio.zig");
const fiber = @import("fiber.zig");
const stack_overflow = @import("stack_overflow.zig");
const fiber_wait = @import("fiber_wait.zig");
const scheduler_module = @import("scheduler.zig");
const tcp = @import("net/tcp.zig");
const tcp_effect = @import("effect/tcp.zig");
const files_effect = @import("effect/files.zig");
const concurrency_effect = @import("effect/concurrency.zig");
const worker_count = @import("worker_count.zig");
const memory_budget = @import("memory_budget.zig");
const single_thread_runtime = @import("single_thread_runtime.zig");
const request_memory = @import("allocator/request_memory.zig");
const access_log = @import("access_log.zig");
const metrics = @import("metrics.zig");

const Domain = host_allocator_module.Domain;
const HostAllocator = host_allocator_module.HostAllocator;

pub const ConnectionError = net.Error ||
    stdio.Error ||
    connection.Error ||
    error{
        StartupFailed,
    };

/// The longest drain a worker accepts: one hour, past any orchestrator's
/// grace period.
const maximum_drain_timeout_milliseconds: u64 = 3_600_000;

/// Result of `init!`, passed from the Roc thread to the loop thread.
const Startup = struct {
    mutex: sync.Mutex = .{},
    done: sync.Condition = .{},
    result: ?Result = null,
    handoff_ready: bool = false,
    /// The process's waiting fibers, made with the handoff.
    waits: ?*scheduler_module.Waits = null,

    const Result = union(enum) {
        ready: Ready,
        failed,
    };

    /// What `init!` returned, and the settings the Roc thread checked.
    const Ready = struct {
        options: bridge.ListenOptions,
        settings: Settings,
    };

    fn finish(self: *Startup, result: Result) void {
        self.mutex.lock();
        defer self.mutex.unlock();
        self.result = result;
        self.done.signal();
    }

    /// The loop thread made the handoff, sized for the application, and
    /// the process's waits.
    fn publishHandoff(self: *Startup, waits: *scheduler_module.Waits) void {
        self.mutex.lock();
        defer self.mutex.unlock();
        self.waits = waits;
        self.handoff_ready = true;
        self.done.signal();
    }

    fn waitHandoff(self: *Startup) *scheduler_module.Waits {
        self.mutex.lock();
        defer self.mutex.unlock();
        while (!self.handoff_ready) self.done.wait(&self.mutex);
        return self.waits.?;
    }

    fn wait(self: *Startup) Result {
        self.mutex.lock();
        defer self.mutex.unlock();
        while (true) {
            if (self.result) |result| return result;
            self.done.wait(&self.mutex);
        }
    }
};

/// Execute the application's startup effects once without starting a supervisor or listener.
pub fn checkInit(environment: anytype) !void {
    stack_overflow.installProcess();
    try stack_overflow.installThread();
    var host_allocator = environment.hostAllocator();
    var roc_host = runtime.makeRocHost(@ptrCast(&host_allocator));
    var application = try initializeApplication(&host_allocator, &roc_host);
    defer if (application.listen_options.tls) |options| options.deinit();
    defer std.heap.smp_allocator.free(application.listen_options.routes);
    for (application.listen_options.routes) |route| std.heap.smp_allocator.free(route);
    deinitializeModel(&application.model_root, &host_allocator, environment.generation);
}

/// The calling thread accepts connections. The first Roc thread runs
/// `init!` before starting any additional Roc threads.
pub fn run(
    environment: anytype,
    limits: connection.Limits,
    listen_port_override: ?u16,
) !void {
    // The Roc thread gets the handoff now and uses it once `init!` returned
    // and the loop sized it for the application's connection limit.
    const handoff = try std.heap.page_allocator.create(event_loop.Handoff);
    var startup = Startup{};
    stack_overflow.installProcess();

    const roc_thread = std.Thread.spawn(
        .{},
        runRocThread(@TypeOf(environment.*)),
        .{ environment, limits, handoff, &startup },
    ) catch diagnostics.fatal("failed to spawn the Roc thread");
    roc_thread.detach();

    try runAfterInit(&startup, handoff, listen_port_override, serveAcceptor);
}

fn runAfterInit(
    startup: *Startup,
    handoff: *event_loop.Handoff,
    listen_port_override: ?u16,
    comptime serve: fn (*Startup, *event_loop.Handoff, ?u16, Startup.Ready) anyerror!noreturn,
) error{StartupFailed}!noreturn {
    const ready = switch (startup.wait()) {
        Startup.Result.ready => |ready| ready,
        Startup.Result.failed => return error.StartupFailed,
    };
    // The detached Roc thread can still be entering waitHandoff or cloning
    // the caller's environment. Keep both owning frames live through exit.
    serve(startup, handoff, listen_port_override, ready) catch |err| exitFailedWorker(err);
}

fn serveAcceptor(
    startup: *Startup,
    handoff: *event_loop.Handoff,
    listen_port_override: ?u16,
    ready: Startup.Ready,
) !noreturn {
    const listen_options = ready.options;
    const application_limits = ready.settings.limits;
    tcp_effect.setThreads(ready.settings.threads) catch |err| switch (err) {
        error.OriginLimitsTooLarge => {
            diagnostics.startupFailed("Tcp.OriginLimits (or HttpClient.Limits) takes up to 1024 connections per origin and 65536 idle connections for each thread");
            return error.StartupFailed;
        },
        error.OutOfMemory => return err,
    };
    handoff.* = try event_loop.Handoff.init(application_limits.maximum_connections);
    handoff.limits = application_limits;
    handoff.http2 = listen_options.http2;
    // One poller for the process: every connection's socket and
    // every waiting fiber's. The Roc threads wait on it; a new job wakes one
    // that is idle.
    const poller = try std.heap.page_allocator.create(poller_backend.Poller);
    poller.* = try poller_backend.Poller.init();
    try poller.registerWake(wait_wake_token);
    handoff.poller = poller;
    const waits = try std.heap.page_allocator.create(scheduler_module.Waits);
    waits.* = .{ .poller = poller };
    fiber_wait.waits = waits;
    handoff.waits = waits;
    handoff.work = try work_queue.Jobs.init(ready.settings.threads, poller);
    if (listen_options.tls) |options| {
        if (supervisor.inherited_listener) |listener| {
            if (listener.unix_path != null) {
                diagnostics.startupFailed("Server.Protocol.Tls requires a TCP endpoint; the inherited listener is Unix");
                return error.StartupFailed;
            }
        }
        const credentials = tls.roxum_tls_credentials_load(options.certificate_chain_path.ptr, options.private_key_path.ptr) orelse {
            diagnostics.startupFailed("could not load TLS certificate chain and matching private key");
            return error.StartupFailed;
        };
        handoff.tls_config = .{
            .credentials = credentials,
            .records = &@import("inbound_tls/records.zig").native,
            .maximum_pending = options.maximum_pending_handshakes,
            .timeout_milliseconds = options.handshake_timeout_milliseconds,
        };
    }
    // After the first accept, the worker and its threads share the configuration
    // until process exit. Startup errors have no live sessions to release.
    var serving = false;
    defer if (!serving) {
        if (handoff.tls_config) |config| tls.roxum_tls_credentials_free(@constCast(config.credentials));
    };
    startup.publishHandoff(waits);
    var endpoint = listen_options.endpoint;
    if (listen_port_override) |port| switch (endpoint) {
        net.Endpoint.tcp => |*address| address.port = port,
        net.Endpoint.unix => {},
    };
    const listener = supervisor.inherited_listener orelse try net.listenEndpoint(endpoint);
    defer net.closeSocket(listener.socket);
    var transferred = supervisor.inherited_listener != null;
    defer if (!transferred) listener.cleanup();

    const workers = listen_options.processes;
    request_memory.setLimit(if (application_limits.request_memory_bytes) |bytes|
        std.math.cast(usize, bytes) orelse std.math.maxInt(usize)
    else
        memory_budget.automatic(workers, ready.settings.threads));
    access_log.start(listen_options.access_log) catch diagnostics.fatal("failed to start the access log");
    if (listen_options.metrics != null) metrics.startWorker(listen_options.routes) catch diagnostics.fatal("failed to start the metrics");
    transferred = try supervisor.notifyReady(listener, workers, application_limits.drain_timeout_milliseconds, listen_options.metrics);
    if (!transferred) try stdio.writeStdoutListener(listener);
    serving = true;
    try event_loop.run(listener.socket, handoff);
}

fn runRocThread(comptime Environment: type) fn (
    *Environment,
    connection.Limits,
    *event_loop.Handoff,
    *Startup,
) void {
    return struct {
        fn run(
            environment: *Environment,
            limits: connection.Limits,
            handoff: *event_loop.Handoff,
            startup: *Startup,
        ) void {
            stack_overflow.installThread() catch diagnostics.fatal("failed to give the Roc thread a signal stack");
            serveDispatched(environment, limits, handoff, startup) catch |err| exitFailedWorker(err);
        }
    }.run;
}

fn serveDispatched(
    environment: anytype,
    limits: connection.Limits,
    handoff: *event_loop.Handoff,
    startup: *Startup,
) !void {
    // Once failure is published, the waiting thread may destroy the allocator.
    errdefer startup.finish(Startup.Result.failed);
    var host_allocator = environment.hostAllocator();
    var roc_host = runtime.makeRocHost(@ptrCast(&host_allocator));
    var application = try initializeApplication(&host_allocator, &roc_host);
    defer if (application.listen_options.tls) |options| options.deinit();
    defer deinitializeModel(
        &application.model_root,
        &host_allocator,
        environment.generation,
    );
    try environment.capturePersistentBaseline();
    const settings = try applyListenOptions(limits, application.listen_options);
    startup.finish(.{ .ready = .{ .options = application.listen_options, .settings = settings } });
    const waits = startup.waitHandoff();

    serveWorkerThreads(environment, settings, handoff, waits, &application.model_root);
}

fn exitFailedWorker(err: anyerror) noreturn {
    diagnostics.hostFailed(err);
    std.c._exit(1);
}

test "only failed Roc initialization can unwind the worker after spawning the Roc thread" {
    var handoff: event_loop.Handoff = undefined;
    var failed = Startup{ .result = Startup.Result.failed };
    const Unexpected = struct {
        fn serve(_: *Startup, _: *event_loop.Handoff, _: ?u16, _: Startup.Ready) !noreturn {
            unreachable;
        }
    };
    try std.testing.expectError(error.StartupFailed, runAfterInit(&failed, &handoff, null, Unexpected.serve));

    inline for ([_]bool{ false, true }) |publish| {
        const Failing = struct {
            fn serve(startup: *Startup, _: *event_loop.Handoff, _: ?u16, _: Startup.Ready) !noreturn {
                var waits: scheduler_module.Waits = undefined;
                if (publish) startup.publishHandoff(&waits);
                return error.StartupFailed;
            }
        };
        const pid = std.c.fork();
        if (pid < 0) return error.ForkFailed;
        if (pid == 0) {
            var startup = Startup{ .result = .{ .ready = undefined } };
            runAfterInit(&startup, &handoff, null, Failing.serve) catch std.c._exit(2);
        }
        var status: c_int = undefined;
        while (std.c.waitpid(pid, &status, 0) != pid) {
            if (@import("net/errno.zig").lastError() != std.c.E.INTR) return error.WaitFailed;
        }
        const bits: u32 = @bitCast(status);
        try std.testing.expect(std.posix.W.IFEXITED(bits));
        try std.testing.expectEqual(@as(u8, 1), std.posix.W.EXITSTATUS(bits));
    }
}

// Detached threads borrow the model and Shared. Keep their owning frames live until process exit.
fn serveWorkerThreads(
    environment: anytype,
    settings: Settings,
    handoff: *event_loop.Handoff,
    waits: *scheduler_module.Waits,
    model_root: *bridge.ModelRoot,
) noreturn {
    // Sockets a request waits on suspend its fiber instead of the thread.
    tcp.fiber_wait = fiber_wait.waitSocketHook;

    const Request = RequestFiber(@TypeOf(environment.*));
    var shared = Request.Shared{
        .limits = settings.limits,
        .handoff = handoff,
        .model_root = model_root,
    };
    // `init!` has run, on this thread alone: the other Roc threads start
    // only now. The interpreter makes its process-wide RocOps on the
    // first call without a lock.
    roc_initialized.store(true, std.builtin.AtomicOrder.release);
    for (1..settings.threads) |index| {
        const own = std.heap.page_allocator.create(@TypeOf(environment.*)) catch |err| exitFailedWorker(err);
        own.* = environment.workerClone();
        const other = std.heap.page_allocator.create(Request.Thread) catch |err| exitFailedWorker(err);
        other.* = .{ .index = index, .environment = own, .io = event_loop.Loop.initRoc(handoff, index), .waits = waits };
        spawnRocThread(Request, other, &shared);
    }
    var thread = Request.Thread{ .index = 0, .environment = environment, .io = event_loop.Loop.initRoc(handoff, 0), .waits = waits };
    serveJobs(Request, &thread, &shared) catch |err| exitFailedWorker(err);
}

/// Set once `init!` has run. A Roc thread other than the first starts only
/// after it.
var roc_initialized = std.atomic.Value(bool).init(false);

fn spawnRocThread(comptime Request: type, thread: *Request.Thread, shared: *Request.Shared) void {
    std.debug.assert(roc_initialized.load(std.builtin.AtomicOrder.acquire));
    const Run = struct {
        fn run(own: *Request.Thread, process: *Request.Shared) void {
            stack_overflow.installThread() catch diagnostics.fatal("failed to give a Roc thread a signal stack");
            serveJobs(Request, own, process) catch |err| exitFailedWorker(err);
        }
    };
    const spawned = std.Thread.spawn(.{}, Run.run, .{ thread, shared }) catch diagnostics.fatal("failed to spawn a Roc thread");
    spawned.detach();
}

/// A Roc thread's work: the process poller's events (connections to read
/// and write, waiting fibers whose wait ended), then its jobs.
fn serveJobs(comptime Request: type, thread: *Request.Thread, shared: *Request.Shared) !noreturn {
    const work = &shared.handoff.work;
    while (true) {
        // What the poller reports goes before new work: a head read now
        // becomes a job, and a resumed request finishes sooner. While an
        // idle thread waits on the poller it gets the events, and busy
        // threads leave the poller to it rather than contend for it.
        // A thread with jobs of its own waiting looks only once per
        // `backlog_poll_nanoseconds` or `backlog_poll_jobs`: a head read
        // meanwhile would queue behind those jobs anyway, and a poll for
        // every job was a system call for every request under load. The
        // bounds keep resumed requests and deadlines from waiting behind a
        // long backlog.
        if (!work.pollerTaken() and (!work.hasOwn(thread.index) or try backlogPollDue(thread))) try pollEvents(Request, thread, false);
        try resumeReady(Request, thread);
        const job = work.next(thread.index) orelse {
            // Nothing queued. Counted idle first, so a job queued after the
            // last look wakes this thread. One idle thread waits on the
            // poller for an event, a deadline, or a new job; the others
            // park until a job comes or the poller is free.
            work.beginIdle();
            if (work.next(thread.index)) |late| {
                work.endIdle();
                try runJob(Request, thread, shared, late);
            } else if (work.takePoller()) {
                try pollEvents(Request, thread, true);
            } else {
                work.park();
                work.endIdle();
            }
            try resumeReady(Request, thread);
            continue;
        };
        try runJob(Request, thread, shared, job);
    }
}

/// Check elapsed time at job boundaries. A running job is not preempted.
const backlog_poll_nanoseconds: u64 = std.time.ns_per_ms;

/// Also poll after this many jobs even when they finish within one millisecond.
const backlog_poll_jobs: u32 = 64;

fn backlogPollDue(thread: anytype) !bool {
    if (thread.jobs_since_poll >= backlog_poll_jobs) return true;
    const now = try net.monotonicNanoseconds();
    return now -| thread.polled_at >= backlog_poll_nanoseconds;
}

test "backlog polling observes elapsed time even without a completed request" {
    const now = try net.monotonicNanoseconds();
    const thread = .{ .jobs_since_poll = @as(u32, 1), .polled_at = now - backlog_poll_nanoseconds, .io = .{ .now = now - backlog_poll_nanoseconds } };
    try std.testing.expect(try backlogPollDue(thread));
}

/// Runs a job a Roc thread took: a stream's next step, or a new request on
/// a fiber of its own.
fn runJob(comptime Request: type, thread: *Request.Thread, shared: *Request.Shared, job: work_queue.Job) !void {
    thread.jobs_since_poll +|= 1;
    switch (job) {
        work_queue.Job.request => |request| try runNewRequest(Request, thread, shared, request),
        work_queue.Job.resumed => |target| try runRequest(Request, thread, target),
    }
}

fn runNewRequest(comptime Request: type, thread: *Request.Thread, shared: *Request.Shared, dispatch: work_queue.Request) !void {
    const handoff = shared.handoff;
    if (!handoff.claimRequest(dispatch)) return;
    const application_limits = shared.limits;
    // Admission: a request that waited too long in the queue, or that
    // would start past the limit of requests in progress, is answered 503
    // without running.
    // One clock read serves the queue timeout and the request's start.
    const now = net.monotonicNanoseconds() catch 0;
    if (admit(handoff, dispatch.queued_at, now, application_limits)) |outcome| {
        const deadline = net.Deadline.afterMilliseconds(application_limits.response_write_timeout_milliseconds) catch net.Deadline{ .expires_at_nanoseconds = 0 };
        thread.io.rejectTaken(dispatch, deadline, outcome, application_limits.request_id_source);
        return;
    }
    const request = try thread.pool.acquire(shared, thread, dispatch, now);
    const target = try thread.fibers.acquire(Request.start, request);
    try runRequest(Request, thread, target);
}

/// Counts the request in progress, or says why it is answered 503 without
/// running. The place is taken before the check, so threads that admit at
/// once stay within the limit.
fn admit(handoff: *event_loop.Handoff, queued_at: u64, now: u64, limits: connection.Limits) ?access_log.Outcome {
    if (handoff.in_progress.fetchAdd(1, std.builtin.AtomicOrder.acq_rel) >= limits.maximum_requests_in_progress) {
        _ = handoff.in_progress.fetchSub(1, std.builtin.AtomicOrder.release);
        return access_log.Outcome.in_progress_full;
    }
    if (now -| queued_at >= limits.queue_timeout_milliseconds * std.time.ns_per_ms) {
        _ = handoff.in_progress.fetchSub(1, std.builtin.AtomicOrder.release);
        return access_log.Outcome.queue_timeout;
    }
    return null;
}

/// Runs a request's fiber until it finishes or waits. A request that waits
/// for the first time takes its values out of the shared request heap, which
/// starts the next request empty: a request that never waits pays nothing
/// for fibers beyond the switch.
fn runRequest(comptime Request: type, thread: *Request.Thread, target: *fiber.Fiber) !void {
    const request: *Request = @ptrCast(@alignCast(target.userdata.?));
    // A request that waited may go on on another thread than it started on
    //: from here it uses this thread's environment, and its heap this
    // thread's cache. One that never waited is still on its own thread.
    if (request.heap) |*heap| {
        thread.environment.adoptStream(heap);
    } else {
        std.debug.assert(request.thread == thread);
    }
    request.thread = thread;
    if (request.dispatch.http2 != null) request.setHttp2Wait(target, false);
    fiber.resumeFiber(target);
    if (target.finished) {
        try finishRequest(request, target);
        thread.pool.release(request);
        thread.fibers.release(target);
        return;
    }
    if (request.heap == null) try request.detach();
    if (request.dispatch.http2 != null) request.setHttp2Wait(target, true);
    // Registered only now that the fiber has suspended: whichever thread
    // the wait ends on may resume it at once.
    try thread.waits.addWaiting(target);
}

/// Drop decoder heaps after request-owned values and before the fiber can be reused.
fn finishRequest(request: anytype, target: *fiber.Fiber) !void {
    defer target.locals.decoders.deinit();
    const abandoned = target.crashed or target.cancelled;
    if (abandoned) tcp_effect.closeHeldBy(target);
    files_effect.closeHeldBy(target);
    concurrency_effect.releaseHeldBy(target);
    if (abandoned) try request.abandon(if (target.cancelled) target.stop.load(std.builtin.AtomicOrder.acquire) else fiber.Stop.none);
    _ = request.shared.handoff.in_progress.fetchSub(1, std.builtin.AtomicOrder.release);
    if (!abandoned) {
        if (request.failure) |err| return err;
    }
}

test "request completion releases retained and active decoder heaps on every terminal path" {
    const Request = struct {
        failure: ?error{RequestFailed} = null,
        shared: struct { handoff: struct { in_progress: std.atomic.Value(usize) } },
        fail_abandon: bool = false,

        fn abandon(self: *@This(), _: fiber.Stop) !void {
            if (self.fail_abandon) return error.AbandonFailed;
        }
    };
    const Exit = enum { completed, failed, crashed, cancelled, abandon_failed };
    const worker = &@import("allocator/http2_memory.zig").shared;
    const baseline = worker.used.load(std.builtin.AtomicOrder.monotonic);
    const target = try fiber.Fiber.create();
    defer target.destroy();
    for ([_]Exit{ Exit.completed, Exit.failed, Exit.crashed, Exit.cancelled, Exit.abandon_failed }) |exit| {
        var request = Request{ .shared = .{ .handoff = .{ .in_progress = std.atomic.Value(usize).init(1) } } };
        target.crashed = exit == Exit.crashed or exit == Exit.abandon_failed;
        target.cancelled = exit == Exit.cancelled;
        const retained = try target.locals.decoders.begin(1);
        _ = try retained.allocator().alloc(u8, 16);
        target.locals.decoders.finish();
        if (target.crashed or target.cancelled) {
            const active = try target.locals.decoders.begin(1);
            _ = try active.allocator().alloc(u8, 16);
        }
        if (exit == Exit.failed) request.failure = error.RequestFailed;
        request.fail_abandon = exit == Exit.abandon_failed;
        const result = finishRequest(&request, target);
        switch (exit) {
            Exit.failed => try std.testing.expectError(error.RequestFailed, result),
            Exit.abandon_failed => try std.testing.expectError(error.AbandonFailed, result),
            else => try result,
        }
        try std.testing.expectEqual(baseline, worker.used.load(std.builtin.AtomicOrder.monotonic));
    }
}

/// Poller token of the wake that a new job, or a wake from another thread,
/// sends the poller of the waiting fibers. Never a fiber's token.
const wait_wake_token: u64 = std.math.maxInt(u64) - 1;

/// Acts on what the process's poller reports: a connection's event on
/// this thread's view of the connections, a waiting fiber whose socket is
/// ready, and the waits whose deadline passed, which go to `ready`. With
/// `block`, first waits for an event, a wake, or the earliest deadline.
fn pollEvents(comptime Request: type, thread: *Request.Thread, block: bool) !void {
    const waits = thread.waits;
    const io = &thread.io;
    const before = net.monotonicNanoseconds() catch return error.ClockFailed;
    const limit: ?u32 = if (block) waits.beginBlockingWait(before) else 0;
    const reported = waits.poller.wait(&thread.raw_events, &thread.events, limit) catch |err| {
        if (block) waits.endBlockingWait();
        return err;
    };
    if (block) waits.endBlockingWait();
    // No longer idle: what it reads now becomes its own work, and a job
    // queued meanwhile wakes another thread. A parked thread takes the
    // poller in its place.
    if (block) {
        io.handoff.work.endIdle();
        io.handoff.work.releasePoller();
    }
    io.readClock();
    thread.polled_at = io.now;
    thread.jobs_since_poll = 0;
    io.handoff.last_poll_at.store(io.now, std.builtin.AtomicOrder.release);
    var took_wake = false;
    for (reported) |event| {
        if (event.kind == poller_backend.Event.Kind.wake) {
            took_wake = true;
            continue;
        }
        if (scheduler_module.isFiberToken(event.token)) {
            try waits.collectEvent(event.token, io.now, &thread.ready, std.heap.smp_allocator);
            continue;
        }
        io.onEvent(event);
    }
    try waits.collectExpired(io.now, &thread.ready, std.heap.smp_allocator);
    if (!block and took_wake) waits.passOnWake();
}

fn resumeReady(comptime Request: type, thread: *Request.Thread) !void {
    for (thread.ready.items) |target| try runRequest(Request, thread, target);
    thread.ready.clearRetainingCapacity();
}

/// One request on its own fiber: the Session that reads and answers it, and
/// the allocator its Roc values use. Requests share the request heap until
/// they wait (`heap` is then their own).
fn RequestFiber(comptime Environment: type) type {
    return struct {
        const Self = @This();

        /// What every Roc thread of the process shares.
        pub const Shared = struct {
            limits: connection.Limits,
            handoff: *event_loop.Handoff,
            model_root: *bridge.ModelRoot,
        };

        /// One Roc thread's own: its environment, whose shared
        /// request heap and page cache only it uses, its scheduler, and the
        /// requests it keeps for reuse.
        pub const Thread = struct {
            /// Which of the process's Roc threads, for its own job queue.
            index: usize,
            environment: *Environment,
            /// This thread's view of the process's connections, which it
            /// reads, writes, and finishes requests on.
            io: event_loop.Loop,
            /// The process's waiting fibers.
            waits: *scheduler_module.Waits,
            fibers: scheduler_module.FiberPool = .{},
            pool: Pool = .{},
            ready: std.ArrayList(*fiber.Fiber) = .empty,
            /// When this thread last looked at the poller, and the jobs it
            /// ran since.
            polled_at: u64 = 0,
            jobs_since_poll: u32 = 0,
            /// Kept here rather than on the stack of each poll: a safe
            /// build fills an `undefined` stack array on every call.
            raw_events: [64]poller_backend.RawEvent = undefined,
            events: [64 * poller_backend.events_per_raw]poller_backend.Event = undefined,
        };

        /// Requests kept for reuse with their Session and its buffers. A
        /// burst of waiting requests may create more; the extra ones are
        /// freed when they end.
        pub const Pool = struct {
            idle: std.ArrayList(*Self) = .empty,

            const maximum_idle = 64;

            pub fn acquire(self: *Pool, shared: *Shared, thread: *Thread, dispatch: work_queue.Request, started_at: u64) !*Self {
                const request = self.idle.pop() orelse try Self.create(shared.limits);
                request.shared = shared;
                request.thread = thread;
                request.dispatch = dispatch;
                request.heap = null;
                request.failure = null;
                request.decode_response_sent = false;
                request.http2_stream_attempted = false;
                request.http2_stream_started = false;
                request.has_http2_stream_head = false;
                request.http2_stream_counted = false;
                request.http2_output_waiting = false;
                request.http2_completion_waiting = false;
                request.http2_stream_finished = false;
                request.http2_body = .{
                    .whole_limit = shared.limits.maximum_body_bytes,
                    .streamed_limit = shared.limits.maximum_streamed_body_bytes,
                };
                request.generation = thread.environment.generation;
                request.host_allocator = thread.environment.hostAllocator();
                request.roc_host = runtime.makeRocHost(@ptrCast(&request.host_allocator));
                request.started_at = started_at;
                return request;
            }

            pub fn release(self: *Pool, request: *Self) void {
                request.session.reader.forget();
                if (self.idle.items.len >= maximum_idle) return request.destroy();
                self.idle.append(std.heap.smp_allocator, request) catch request.destroy();
            }
        };

        shared: *Shared = undefined,
        /// The Roc thread running the request now. It changes only when the
        /// request resumes after a wait, once its values are in `heap`.
        thread: *Thread = undefined,
        dispatch: work_queue.Request = undefined,
        session: *connection.Session,
        generation: usize = 0,
        host_allocator: HostAllocator = undefined,
        roc_host: bridge.RocHost = undefined,
        /// The connection's side of a written body's guard.
        watch: event_loop.ClientWatch = undefined,
        heap: ?Environment.Stream = null,
        /// Set when the request failed in a way that stops the worker; the
        /// thread returns it once the fiber has finished.
        failure: ?anyerror = null,
        /// When the Roc thread took the request from the queue.
        started_at: u64 = 0,
        decode_response_sent: bool = false,
        http2_stream_attempted: bool = false,
        http2_stream_started: bool = false,
        has_http2_stream_head: bool = false,
        http2_stream_head: @import("http2/deferred_response.zig").Response = undefined,
        http2_stream_counted: bool = false,
        http2_output_waiting: bool = false,
        http2_completion_waiting: bool = false,
        http2_stream_finished: bool = false,
        http2_semantics: bridge.ResponseRequestSemantics = bridge.ResponseRequestSemantics.regular,
        http2_body: struct {
            failed: bool = false,
            whole_limit: u64 = 0,
            streamed_limit: u64 = 0,
            waiting_limit: ?u64 = null,
        } = .{},

        fn create(limits: connection.Limits) !*Self {
            const self = try std.heap.smp_allocator.create(Self);
            errdefer std.heap.smp_allocator.destroy(self);
            const session = try std.heap.page_allocator.create(connection.Session);
            session.* = connection.Session.initWithLimits(undefined, limits);
            // Bytes a slow reader does not accept at once go back to the loop.
            session.defer_buffered_writes = true;
            self.* = .{ .session = session };
            return self;
        }

        fn destroy(self: *Self) void {
            self.session.reader.deinit();
            std.heap.page_allocator.destroy(self.session);
            std.heap.smp_allocator.destroy(self);
        }

        /// Moves the request's values into a heap of its own. The request's
        /// allocator is updated in place, so the Roc host and the saved
        /// allocator context, which point at it, follow.
        fn detach(self: *Self) !void {
            const environment = self.thread.environment;
            self.heap = try environment.detachRequest();
            self.host_allocator = environment.streamHostAllocator(&self.heap.?);
        }

        /// Frees the values of a request that crashed (`stop` is `none`), or
        /// that stopped at a wait while it wrote its body,
        /// without running their decrefs. A crash before the head is
        /// answered 500; after the head, the connection only closes.
        fn abandon(self: *Self, stop: fiber.Stop) !void {
            const shared = self.shared;
            const environment = self.thread.environment;
            if (self.dispatch.http2 != null) {
                self.releaseHttp2Stream();
                if (self.heap) |*heap| environment.abandonStream(heap) else try environment.abandonRequest();
                self.heap = null;
                self.thread.io.finishHttp2(self.dispatch, if (self.decode_response_sent or (stop == fiber.Stop.drained and self.http2_stream_finished)) null else switch (stop) {
                    fiber.Stop.none => access_log.Outcome.crashed,
                    fiber.Stop.client_gone => access_log.Outcome.client_closed,
                    fiber.Stop.drained => access_log.Outcome.encode_failed,
                });
                return;
            }
            self.session.discardPendingOutput();
            const head_sent = self.session.abandonWritten();
            if (self.heap) |*heap| environment.abandonStream(heap) else try environment.abandonRequest();
            self.heap = null;
            if (head_sent) {
                const written_entry = self.accessEntry();
                const outcome = switch (stop) {
                    fiber.Stop.none => access_log.Outcome.crashed,
                    fiber.Stop.client_gone => access_log.Outcome.client_closed,
                    fiber.Stop.drained => access_log.Outcome.drained,
                };
                return self.thread.io.failWritten(self.dispatch, &written_entry, outcome);
            }
            const deadline = net.Deadline.afterMilliseconds(shared.limits.response_write_timeout_milliseconds) catch net.Deadline{ .expires_at_nanoseconds = 0 };
            const entry = self.accessEntry();
            self.thread.io.fail(self.dispatch, deadline, &entry);
        }

        /// The request's access log entry, as its session filled it in, with
        /// when it started and how long it waited in the queue.
        fn accessEntry(self: *const Self) access_log.Entry {
            var entry = self.session.access;
            const dispatched_at = self.dispatch.queued_at;
            entry.started_at = dispatched_at;
            entry.queue_nanoseconds = self.started_at -| dispatched_at;
            return entry;
        }

        pub fn start(target: *fiber.Fiber) void {
            const self: *Self = @ptrCast(@alignCast(target.userdata.?));
            self.serve() catch |err| {
                self.failure = err;
            };
        }

        fn setHttp2Wait(self: *Self, target: *fiber.Fiber, parked: bool) void {
            const item = &self.shared.handoff.connections[self.dispatch.slot];
            item.lock.lock();
            defer item.lock.unlock();
            const protocol = item.http2 orelse unreachable;
            const ticket = self.dispatch.http2.?;
            const execution = protocol.execution(ticket) orelse unreachable;
            const ends_on_drain = target.locals.http2_drain != null and !self.http2_stream_finished;
            execution.waiter = if (parked) .{ .target = target, .serial = target.wait_serial, .body_limit = self.http2_body.waiting_limit, .output = self.http2_output_waiting, .completion = self.http2_completion_waiting, .ends_on_drain = ends_on_drain } else null;
            if (self.http2_completion_waiting and execution.finishing and !protocol.failed and !protocol.closed and
                (execution.response_complete or protocol.terminals[ticket.slot].selection == @import("http2/terminal_fields.zig").Selection.normal))
            {
                if (parked and execution.response_complete) fiber_wait.wake(target, target.wait_serial);
                return;
            }
            if (protocol.streams.leases.runningStream(ticket) == null) {
                if (parked) {
                    fiber_wait.wakeStopped(target, target.wait_serial, fiber.Stop.client_gone);
                } else {
                    target.stop.store(fiber.Stop.client_gone, std.builtin.AtomicOrder.release);
                }
            } else if (protocol.draining and ends_on_drain and !execution.finishing) {
                if (parked) {
                    fiber_wait.wakeStopped(target, target.wait_serial, fiber.Stop.drained);
                } else {
                    _ = target.stop.cmpxchgStrong(fiber.Stop.none, fiber.Stop.drained, std.builtin.AtomicOrder.acq_rel, std.builtin.AtomicOrder.acquire);
                }
            } else if (parked) {
                if (protocol.waitReady(ticket, self.http2_body.waiting_limit, self.http2_output_waiting) != 0)
                    fiber_wait.wake(target, target.wait_serial);
            }
        }

        fn releaseHttp2Stream(self: *Self) void {
            if (self.has_http2_stream_head) {
                const item = &self.shared.handoff.connections[self.dispatch.slot];
                item.lock.lock();
                defer item.lock.unlock();
                self.http2_stream_head.deinit();
                self.has_http2_stream_head = false;
            }
            if (self.http2_stream_counted) {
                _ = self.shared.handoff.active_streams.fetchSub(1, std.builtin.AtomicOrder.monotonic);
                self.http2_stream_counted = false;
            }
        }

        const RunningWriter = struct {
            protocol: *@import("http2/connection.zig").Connection,
            ticket: @import("http2/requests.zig").Ticket,
            id: @import("http2/engine.zig").StreamId,
        };

        // The caller holds the connection lock until the writer is no longer used.
        fn runningWriterLocked(self: *Self, item: *event_loop.Connection) ?RunningWriter {
            if (item.generation != self.dispatch.generation) return null;
            const protocol = item.http2 orelse return null;
            const ticket = self.dispatch.http2.?;
            protocol.expire(net.monotonicNanoseconds() catch return null);
            if (protocol.failed or protocol.closed) return null;
            const id = protocol.streams.leases.runningStream(ticket) orelse return null;
            return .{ .protocol = protocol, .ticket = ticket, .id = id };
        }

        fn startHttp2Stream(ptr: *anyopaque, response: *const bridge.HttpResponse, keep_alive: u64, keep_alive_bytes: []const u8, ends_on_drain: bool, content_length: ?u64, gzip_body: bool) bool {
            const self: *Self = @ptrCast(@alignCast(ptr));
            self.http2_stream_attempted = true;
            // These HTTP/1 writer modes need their own HTTP/2 lifecycle contract.
            if (gzip_body or response.trailers.items().len != 0) return false;
            const item = &self.shared.handoff.connections[self.dispatch.slot];
            item.lock.lock();
            defer item.lock.unlock();
            const writer = self.runningWriterLocked(item) orelse return false;
            const protocol = writer.protocol;
            const ticket = writer.ticket;
            const id = writer.id;
            // Charge only transmitted fields. Sized writers supply their real length below.
            var head = response.*;
            head.body = std.mem.zeroes(bridge.HttpResponseBody);
            head.body.tag = bridge.HttpResponseBodyTag.Empty;
            head.incref(1);
            var owned = @import("bridge/http2_response.zig").OwnedResponse.init(head, &self.roc_host, protocol.budget.allocator(), self.http2_semantics, .{
                .header_bytes = protocol.owner.engine.limits.header_bytes,
                .body_bytes = 0,
                .synthesize_length = false,
            }) catch return false;
            defer owned.deinit();
            const bodyless = self.http2_semantics == bridge.ResponseRequestSemantics.head or response.status == 204 or response.status == 205 or response.status == 304;
            var status = response.status;
            if (!bodyless) {
                const count = &self.shared.handoff.active_streams;
                if (count.fetchAdd(1, std.builtin.AtomicOrder.monotonic) >= self.shared.limits.maximum_streams) {
                    _ = count.fetchSub(1, std.builtin.AtomicOrder.monotonic);
                    status = 503;
                } else self.http2_stream_counted = true;
            }
            var fields: [64]@import("http2/engine.zig").Header = undefined;
            var field_count = owned.headers.len;
            @memcpy(fields[0..field_count], owned.headers);
            var length_buffer: [20]u8 = undefined;
            if (content_length) |length| {
                if (status != 204 and status != 304) {
                    if (field_count == fields.len) return false;
                    const value = std.fmt.bufPrint(&length_buffer, "{d}", .{if (status == 205) @as(u64, 0) else length}) catch unreachable;
                    fields[field_count] = .{ .name = "content-length", .value = value };
                    field_count += 1;
                }
            }
            if (bodyless or (status == 503 and !self.http2_stream_counted)) {
                // Bodyless and quota replies skip the callback and use the finite
                // response cleanup path after rocHandle returns.
                self.http2_stream_head = @import("http2/deferred_response.zig").Response.init(protocol.budget.allocator(), protocol.owner.engine, id, status, if (bodyless) fields[0..field_count] else &.{}, "", &.{}) catch return false;
                self.has_http2_stream_head = true;
            } else {
                const engine = protocol.owner.engine;
                const payload = if (keep_alive == 0) &.{} else keep_alive_bytes;
                if (content_length) |length| {
                    if (payload.len != 0) return false;
                    engine.beginSizedStreamingResponse(id, status, fields[0..field_count], length) catch return false;
                } else {
                    engine.beginStreamingResponseWithKeepAlive(id, status, fields[0..field_count], payload) catch return false;
                }
                if (payload.len != 0) {
                    const active = protocol.execution(ticket).?;
                    active.keep_alive_interval = keep_alive *| std.time.ns_per_ms;
                    active.last_write_at = protocol.now;
                }
                self.http2_stream_started = true;
                if (ends_on_drain) fiber.currentLocals().?.http2_drain = .{ .context = self, .finish = finishDrainedHttp2Stream };
            }
            protocol.owner.runnable = true;
            protocol.deadlines[ticket.slot] = protocol.now +| protocol.write_timeout;
            protocol.writing[ticket.slot] = true;
            if (protocol.access[ticket.slot]) |*entry| {
                entry.status = status;
                if (!bodyless and !self.http2_stream_counted) entry.outcome = access_log.Outcome.stream_limit;
            }
            if (self.http2_stream_started) self.thread.io.driveHttp2Output(self.dispatch);
            return self.http2_stream_started;
        }

        fn writeHttp2Stream(ptr: *anyopaque, bytes: []const u8) bool {
            const self: *Self = @ptrCast(@alignCast(ptr));
            if (!self.http2_stream_started or self.http2_stream_finished) return false;
            // Complete one application write across all its DATA chunks.
            const locals = fiber.currentLocals().?;
            const drain = locals.http2_drain;
            locals.http2_drain = null;
            defer locals.http2_drain = drain;
            const ok = self.writeHttp2Bytes(bytes);
            if (!ok) {
                self.http2_stream_started = false;
                self.stopHttp2IfCancelled();
            }
            return ok;
        }

        fn stopHttp2IfCancelled(self: *Self) void {
            const cancelled = blk: {
                const item = &self.shared.handoff.connections[self.dispatch.slot];
                item.lock.lock();
                defer item.lock.unlock();
                if (item.generation != self.dispatch.generation) break :blk true;
                const protocol = item.http2 orelse break :blk true;
                break :blk protocol.failed or protocol.closed or protocol.streams.leases.runningStream(self.dispatch.http2.?) == null;
            };
            if (cancelled) {
                fiber.current().?.stop.store(fiber.Stop.client_gone, std.builtin.AtomicOrder.release);
                fiber_wait.cancelCurrent();
            }
        }

        fn writeHttp2Bytes(self: *Self, bytes: []const u8) bool {
            var offset: usize = 0;
            var first = true;
            while (first or offset < bytes.len) {
                first = false;
                const accepted = blk: {
                    const item = &self.shared.handoff.connections[self.dispatch.slot];
                    item.lock.lock();
                    defer item.lock.unlock();
                    const writer = self.runningWriterLocked(item) orelse return false;
                    const protocol = writer.protocol;
                    const ticket = writer.ticket;
                    const id = writer.id;
                    const count = @min(bytes.len - offset, protocol.owner.engine.limits.stream_chunk_bytes);
                    if (!(protocol.owner.engine.writeStreamingResponse(id, bytes[offset..][0..count]) catch return false)) break :blk false;
                    offset += count;
                    if (count != 0) protocol.executions[ticket.slot].last_write_at = protocol.now;
                    protocol.owner.runnable = true;
                    if (protocol.access[ticket.slot]) |*entry| entry.body_bytes += count;
                    self.thread.io.driveHttp2Output(self.dispatch);
                    break :blk true;
                };
                if (!accepted) {
                    self.waitHttp2Output();
                    first = true;
                }
            }
            return true;
        }

        fn tryHttp2Write(ptr: *anyopaque, bytes: []const u8) u8 {
            const self: *Self = @ptrCast(@alignCast(ptr));
            if (!self.http2_stream_started or self.http2_stream_finished) return 4;
            const result = self.tryHttp2WriteLocked(bytes);
            if (result == 3) {
                self.http2_stream_started = false;
                self.stopHttp2IfCancelled();
            }
            return result;
        }

        fn tryHttp2WriteLocked(self: *Self, bytes: []const u8) u8 {
            const item = &self.shared.handoff.connections[self.dispatch.slot];
            item.lock.lock();
            defer item.lock.unlock();
            if (item.generation != self.dispatch.generation) return 3;
            const protocol = item.http2 orelse return 3;
            if (bytes.len > protocol.owner.engine.limits.stream_chunk_bytes) return 5;
            const ticket = self.dispatch.http2.?;
            protocol.expire(net.monotonicNanoseconds() catch return 3);
            if (protocol.failed or protocol.closed) return 3;
            const id = protocol.streams.leases.runningStream(ticket) orelse return 3;
            if (!(protocol.owner.engine.writeStreamingResponse(id, bytes) catch return 3)) return 2;
            if (bytes.len != 0) protocol.executions[ticket.slot].last_write_at = protocol.now;
            if (protocol.access[ticket.slot]) |*entry| entry.body_bytes += bytes.len;
            protocol.owner.runnable = true;
            self.thread.io.driveHttp2Output(self.dispatch);
            return 0;
        }

        fn waitHttp2Duplex(ptr: *anyopaque, interest: u8) u8 {
            const self: *Self = @ptrCast(@alignCast(ptr));
            if (!self.http2_stream_started or self.http2_stream_finished or interest == 0 or interest > 3) return 4;
            self.http2_body.waiting_limit = if (interest & 1 != 0) self.http2_body.streamed_limit else null;
            self.http2_output_waiting = interest & 2 != 0;
            defer {
                self.http2_body.waiting_limit = null;
                self.http2_output_waiting = false;
            }
            while (true) {
                const result = blk: {
                    const item = &self.shared.handoff.connections[self.dispatch.slot];
                    item.lock.lock();
                    defer item.lock.unlock();
                    if (item.generation != self.dispatch.generation) break :blk @as(u8, 5);
                    const protocol = item.http2 orelse break :blk @as(u8, 5);
                    const ticket = self.dispatch.http2.?;
                    protocol.expire(net.monotonicNanoseconds() catch break :blk @as(u8, 5));
                    if (protocol.failed or protocol.closed or protocol.streams.leases.runningStream(ticket) == null) break :blk @as(u8, 5);
                    if (protocol.executions[ticket.slot].finishing) break :blk @as(u8, 4);
                    break :blk protocol.waitReady(ticket, self.http2_body.waiting_limit, self.http2_output_waiting);
                };
                if (result == 5) self.stopHttp2IfCancelled();
                if (result != 0) return result;
                // Parking rechecks both interests under the connection lock.
                _ = fiber_wait.waitSocket(-1, 0, std.math.maxInt(u64)) orelse unreachable;
                fiber_wait.stopIfStreamEnds();
            }
        }

        fn waitHttp2Output(self: *Self) void {
            self.http2_output_waiting = true;
            _ = fiber_wait.waitSocket(-1, 0, std.math.maxInt(u64)) orelse unreachable;
            self.http2_output_waiting = false;
            fiber_wait.stopIfStreamEnds();
        }

        fn submitHttp2StreamHead(self: *Self) bool {
            const item = &self.shared.handoff.connections[self.dispatch.slot];
            item.lock.lock();
            defer item.lock.unlock();
            if (!self.has_http2_stream_head) return false;
            const head = &self.http2_stream_head;
            const protocol = item.http2 orelse return false;
            protocol.expire(net.monotonicNanoseconds() catch return false);
            if (protocol.failed or protocol.closed) return false;
            const id = protocol.streams.leases.runningStream(self.dispatch.http2.?) orelse return false;
            head.submit(protocol.owner.engine, id) catch return false;
            std.debug.assert(protocol.streams.leases.commitResponse(self.dispatch.http2.?));
            protocol.streams.clearExpiryResponse(self.dispatch.http2.?);
            protocol.terminals[self.dispatch.http2.?.slot].deinit();
            protocol.owner.runnable = true;
            self.thread.io.driveHttp2Output(self.dispatch);
            return true;
        }

        fn setHttp2Route(ptr: *anyopaque, route: []const u8) void {
            const self: *Self = @ptrCast(@alignCast(ptr));
            const item = &self.shared.handoff.connections[self.dispatch.slot];
            item.lock.lock();
            defer item.lock.unlock();
            const protocol = item.http2 orelse return;
            const ticket = self.dispatch.http2.?;
            if (protocol.streams.leases.runningStream(ticket) == null) return;
            if (protocol.access[ticket.slot]) |*entry| entry.route.set(route);
        }

        fn finishDrainedHttp2Stream(ptr: *anyopaque) void {
            const self: *Self = @ptrCast(@alignCast(ptr));
            _ = self.finishHttp2WriterImpl(&.{}, true);
        }

        fn finishHttp2Stream(self: *Self) bool {
            if (self.http2_stream_finished) return true;
            return finishHttp2Writer(self, &.{}) == 0;
        }

        fn finishHttp2Writer(ptr: *anyopaque, trailers: []const abi.HttpResponseHeader) u8 {
            const self: *Self = @ptrCast(@alignCast(ptr));
            const result = self.finishHttp2WriterImpl(trailers, false);
            if (result == 3) {
                self.http2_stream_started = false;
                self.stopHttp2IfCancelled();
            }
            return result;
        }

        const Http2Header = @import("http2/engine.zig").Header;

        fn borrowTrailers(trailers: []const abi.HttpResponseHeader, storage: []Http2Header) ?[]const Http2Header {
            if (trailers.len > storage.len) return null;
            // Short Roc strings live inline. Borrow the original list elements until submission.
            for (trailers, 0..) |*header, index| storage[index] = .{ .name = header.name.asSlice(), .value = header.value.asSlice() };
            return storage[0..trailers.len];
        }

        fn finishHttp2WriterImpl(self: *Self, trailers: []const abi.HttpResponseHeader, drained: bool) u8 {
            if (!self.http2_stream_started or self.http2_stream_finished) return 4;
            var storage: [64]Http2Header = undefined;
            const fields = borrowTrailers(trailers, &storage) orelse return 2;
            {
                const item = &self.shared.handoff.connections[self.dispatch.slot];
                item.lock.lock();
                defer item.lock.unlock();
                const protocol = item.http2 orelse return 3;
                protocol.expire(net.monotonicNanoseconds() catch return 3);
                if (protocol.failed or protocol.closed) return 3;
                var copied = @import("http2/terminal_fields.zig").Fields.init(protocol.budget.allocator(), protocol.owner.engine, fields) catch |err| return switch (err) {
                    error.InvalidHeaders, error.LimitExceeded => 2,
                    else => 3,
                };
                const selected_at = net.monotonicNanoseconds() catch {
                    copied.deinit();
                    return 3;
                };
                protocol.expire(selected_at);
                protocol.selectPreparedCompletion(self.dispatch.http2.?, copied) catch |err| return switch (err) {
                    error.InvalidHeaders, error.LimitExceeded => 2,
                    error.InvalidState => 4,
                    else => 3,
                };
                protocol.streams.entries[self.dispatch.http2.?.slot].drain_completion = drained;
                self.thread.io.driveHttp2Output(self.dispatch);
            }
            self.http2_completion_waiting = true;
            defer self.http2_completion_waiting = false;
            while (true) {
                const done = blk: {
                    const item = &self.shared.handoff.connections[self.dispatch.slot];
                    item.lock.lock();
                    defer item.lock.unlock();
                    const protocol = item.http2 orelse return 3;
                    const execution = protocol.execution(self.dispatch.http2.?) orelse return 3;
                    if (execution.response_complete) break :blk true;
                    if (protocol.failed or protocol.closed or protocol.terminals[self.dispatch.http2.?.slot].selection != @import("http2/terminal_fields.zig").Selection.normal) return 3;
                    break :blk false;
                };
                if (done) {
                    self.http2_stream_finished = true;
                    return 0;
                }
                _ = fiber_wait.waitSocket(-1, 0, std.math.maxInt(u64)) orelse unreachable;
                fiber_wait.stopIfStreamEnds();
            }
        }

        fn abortHttp2Stream(ptr: *anyopaque) void {
            const self: *Self = @ptrCast(@alignCast(ptr));
            self.http2_stream_started = false;
        }

        fn serveHttp2(self: *Self) !void {
            allocator_context.setCurrent(.{ .host_allocator = &self.host_allocator, .domain = Domain.request, .generation = self.generation });
            const failure = self.invokeHttp2() catch access_log.Outcome.encode_failed;
            self.releaseHttp2Stream();
            request_debug.endRequest();
            allocator_context.clearCurrent();
            const environment = self.thread.environment;
            if (self.heap) |*heap| try environment.releaseStream(heap) else try environment.resetRequest();
            self.heap = null;
            self.thread.io.finishHttp2(self.dispatch, failure);
        }

        fn requestExecutionTrailers(ptr: *anyopaque, duration: u64, trailers: []const abi.HttpResponseHeader) u8 {
            const self: *Self = @ptrCast(@alignCast(ptr));
            var storage: [64]Http2Header = undefined;
            const fields = borrowTrailers(trailers, &storage) orelse return 2;
            const item = &self.shared.handoff.connections[self.dispatch.slot];
            item.lock.lock();
            defer item.lock.unlock();
            const protocol = item.http2 orelse return 3;
            const ticket = self.dispatch.http2.?;
            protocol.expire(net.monotonicNanoseconds() catch return 3);
            if (protocol.failed or protocol.closed) return 3;
            protocol.registerExpiryTrailers(ticket, duration, fields) catch |err| return switch (err) {
                error.InvalidHeaders, error.LimitExceeded => 2,
                error.InvalidState => 4,
                else => 3,
            };
            protocol.expire(net.monotonicNanoseconds() catch return 3);
            return if (protocol.streams.leases.runningStream(ticket) == null) 3 else 0;
        }

        fn decodeExhausted(ptr: *anyopaque, fallback: abi.HostRequestExecutionDecodeFallback) void {
            const self: *Self = @ptrCast(@alignCast(ptr));
            switch (fallback.tag) {
                abi.HostRequestExecutionDecodeFallbackTag.Finite => {
                    if (self.http2_stream_attempted) return;
                    const response = fallback.payload_finite();
                    response.incref(1);
                    self.submitFiniteHttp2(response, null) catch return;
                },
                abi.HostRequestExecutionDecodeFallbackTag.Stream => {
                    if (!self.http2_stream_started or self.http2_stream_finished) return;
                    const completion = fallback.payload_stream();
                    const remaining = completion.remaining.items();
                    if (remaining.len != 0 and !writeHttp2Stream(self, remaining)) return;
                    if (finishHttp2Writer(self, completion.trailers.items()) != 0) return;
                },
            }
            self.decode_response_sent = true;
        }

        fn requestExecutionResponse(ptr: *anyopaque, duration: u64, response: bridge.HttpResponse, roc_host: *bridge.RocHost) @import("effect/request_execution.zig").Result {
            const Result = @import("effect/request_execution.zig").Result;
            const self: *Self = @ptrCast(@alignCast(ptr));
            const item = &self.shared.handoff.connections[self.dispatch.slot];
            item.lock.lock();
            defer item.lock.unlock();
            const protocol = item.http2 orelse {
                response.decref(roc_host);
                return Result.closed;
            };
            const ticket = self.dispatch.http2.?;
            const now = net.monotonicNanoseconds() catch diagnostics.fatal("monotonic clock read failed");
            protocol.expire(now);
            const id = protocol.streams.leases.runningStream(ticket);
            if (protocol.failed or protocol.closed or id == null) {
                response.decref(roc_host);
                return Result.closed;
            }
            var owned = @import("bridge/http2_response.zig").OwnedResponse.init(response, roc_host, protocol.budget.allocator(), self.http2_semantics, .{
                .header_bytes = protocol.owner.engine.limits.header_bytes,
                .body_bytes = protocol.owner.engine.limits.response_bytes,
            }) catch return Result.invalid;
            defer owned.deinit();
            var copied = @import("http2/deferred_response.zig").Response.init(protocol.budget.allocator(), protocol.owner.engine, id.?, owned.response.status, owned.headers, owned.body, owned.trailers) catch return Result.invalid;
            if (!protocol.streams.leases.limitExecution(ticket, duration, std.math.maxInt(u64))) {
                copied.deinit();
                return Result.closed;
            }
            protocol.streams.clearExpiryResponse(ticket);
            protocol.terminals[ticket.slot].deinit();
            protocol.streams.entries[ticket.slot].expiry_response = copied;
            protocol.expire(net.monotonicNanoseconds() catch diagnostics.fatal("monotonic clock read failed"));
            return if (protocol.streams.leases.runningStream(ticket) == null) Result.closed else Result.installed;
        }

        fn requestExecution(ptr: *anyopaque, duration: ?u64) ?u64 {
            const self: *Self = @ptrCast(@alignCast(ptr));
            const item = &self.shared.handoff.connections[self.dispatch.slot];
            item.lock.lock();
            defer item.lock.unlock();
            const protocol = item.http2 orelse return null;
            const ticket = self.dispatch.http2 orelse return null;
            const now = net.monotonicNanoseconds() catch diagnostics.fatal("monotonic clock read failed");
            protocol.expire(now);
            if (protocol.failed or protocol.closed) return null;
            _ = protocol.streams.leases.runningStream(ticket) orelse return null;
            if (duration) |nanoseconds| {
                // The cap is already installed at HEADERS completion. Tightening
                // this lease cannot extend it, even when the requested sum saturates.
                if (!protocol.streams.leases.limitExecution(ticket, nanoseconds, std.math.maxInt(u64))) return null;
                protocol.expire(now);
                _ = protocol.streams.leases.runningStream(ticket) orelse return null;
            }
            return protocol.streams.leases.headersElapsed(ticket, now);
        }

        fn http2BodyLimit(ptr: *anyopaque, bytes: u64, whole: bool) void {
            const self: *Self = @ptrCast(@alignCast(ptr));
            if (whole) self.http2_body.whole_limit = bytes else self.http2_body.streamed_limit = bytes;
        }

        fn bodyResult(tag: abi.HostBodyRequestReadTag) abi.HostBodyRequestRead {
            return .{ .tag = tag, .payload = std.mem.zeroes(abi.HostBodyRequestReadPayload) };
        }

        fn http2BodyRead(ptr: *anyopaque, maximum: u64, whole: bool) abi.HostBodyRequestRead {
            const self: *Self = @ptrCast(@alignCast(ptr));
            while (true) {
                const result = blk: {
                    const item = &self.shared.handoff.connections[self.dispatch.slot];
                    item.lock.lock();
                    defer item.lock.unlock();
                    break :blk self.readHttp2BodyLocked(maximum, whole);
                };
                if (result) |value| {
                    self.http2_body.waiting_limit = null;
                    if (value.tag == abi.HostBodyRequestReadTag.Closed) {
                        fiber.current().?.stop.store(fiber.Stop.client_gone, std.builtin.AtomicOrder.release);
                        fiber_wait.cancelCurrent();
                    }
                    return value;
                }
                // No borrowed input or connection lock crosses this suspension.
                // setHttp2Wait rechecks readiness after the fiber has parked.
                _ = fiber_wait.waitSocket(-1, 0, std.math.maxInt(u64)) orelse unreachable;
            }
        }

        fn readHttp2BodyLocked(self: *Self, maximum: u64, whole: bool) ?abi.HostBodyRequestRead {
            const item = &self.shared.handoff.connections[self.dispatch.slot];
            const protocol = item.http2 orelse return bodyResult(abi.HostBodyRequestReadTag.Closed);
            const ticket = self.dispatch.http2.?;
            protocol.expire(net.monotonicNanoseconds() catch diagnostics.fatal("monotonic clock read failed"));
            if (protocol.failed or protocol.closed) return bodyResult(abi.HostBodyRequestReadTag.Closed);
            const id = protocol.streams.leases.runningStream(ticket) orelse return bodyResult(abi.HostBodyRequestReadTag.Closed);
            if (self.http2_stream_started) {
                if (self.http2_stream_finished or protocol.executions[ticket.slot].finishing) return bodyResult(abi.HostBodyRequestReadTag.Closed);
            } else protocol.owner.engine.checkDispatchable(id) catch return bodyResult(abi.HostBodyRequestReadTag.Closed);
            const input = protocol.streams.runningInput(ticket) orelse return bodyResult(abi.HostBodyRequestReadTag.Closed);
            if (input.phase == @import("http2/input.zig").Phase.rejected) return bodyResult(abi.HostBodyRequestReadTag.Closed);
            if (self.http2_body.failed) return bodyResult(abi.HostBodyRequestReadTag.Failed);
            if (whole and input.received_bytes > self.shared.limits.maximum_body_bytes) {
                // Record the local refusal before the reset can close the stream.
                if (protocol.access[ticket.slot]) |*entry| {
                    if (entry.outcome == access_log.Outcome.handled) entry.outcome = access_log.Outcome.too_large;
                }
                protocol.owner.cancel(id) catch {
                    protocol.failed = true;
                };
                return bodyResult(abi.HostBodyRequestReadTag.Closed);
            }
            const limit = if (whole) @min(self.http2_body.whole_limit, self.shared.limits.maximum_body_bytes) else self.http2_body.streamed_limit;
            if (protocol.execution(ticket)) |execution| execution.input_discard_limit = if (whole) self.shared.limits.maximum_body_bytes else std.math.maxInt(u64);
            if (input.received_bytes > limit) return bodyResult(abi.HostBodyRequestReadTag.TooLarge);
            var chunk: [body_effect.maximum_read_bytes]u8 = undefined;
            const requested = std.math.cast(usize, maximum) orelse std.math.maxInt(usize);
            const read = protocol.owner.engine.readRequest(id, chunk[0..@min(requested, chunk.len)]) catch {
                protocol.failed = true;
                return bodyResult(abi.HostBodyRequestReadTag.Closed);
            };
            const count = switch (read) {
                @import("http2/engine.zig").ReadResult.pending => {
                    self.http2_body.waiting_limit = limit;
                    return null;
                },
                @import("http2/engine.zig").ReadResult.end => return bodyResult(abi.HostBodyRequestReadTag.End),
                @import("http2/engine.zig").ReadResult.data => |count| count,
            };
            const owned = @import("bridge/request.zig").rocByteListFromSliceChecked(chunk[0..count], .{
                .roc_host = &self.roc_host,
                .try_alloc = runtime.tryAllocWithHost,
            }) catch {
                self.http2_body.failed = true;
                return bodyResult(abi.HostBodyRequestReadTag.Failed);
            };
            var result = bodyResult(abi.HostBodyRequestReadTag.Chunk);
            const payload: *abi.RocListWith(u8, false) = @ptrCast(@alignCast(&result.payload));
            payload.* = owned;
            protocol.owner.runnable = true;
            self.thread.io.driveHttp2Output(self.dispatch);
            return result;
        }

        fn invokeHttp2(self: *Self) !?access_log.Outcome {
            const item = &self.shared.handoff.connections[self.dispatch.slot];
            const ticket = self.dispatch.http2.?;
            const body_token = body_effect.activateReader(.{ .context = self, .read = http2BodyRead, .limit = http2BodyLimit });
            defer body_effect.deactivate();
            const request = blk: {
                item.lock.lock();
                defer item.lock.unlock();
                const protocol = item.http2 orelse return access_log.Outcome.encode_failed;
                const remote: bridge.RemoteAddress = switch (item.accepted.remote_address) {
                    net.PeerAddress.unix => bridge.RemoteAddress.unix,
                    net.PeerAddress.v4 => |ip| .{ .v4 = .{ .octets = ip, .port = item.accepted.remote_port } },
                    net.PeerAddress.v6 => |ip| .{ .v6 = .{ .segments = ip, .port = item.accepted.remote_port } },
                };
                const input = protocol.streams.runningInput(ticket) orelse return access_log.Outcome.encode_failed;
                const id = if (protocol.access[ticket.slot]) |entry| entry.request_id else @import("request_id.zig").decideFields(self.shared.limits.request_id_source, input.fields.items);
                var method: []const u8 = "";
                var path: []const u8 = "";
                var trace: ?[]const u8 = null;
                for (input.fields.items) |field| {
                    if (std.mem.eql(u8, field.name, ":method")) method = field.value;
                    if (std.mem.eql(u8, field.name, ":path")) path = field.value;
                    if (std.mem.eql(u8, field.name, "traceparent")) trace = field.value;
                }
                request_debug.beginRequest(method, path, id.slice(), trace);
                if (protocol.access[ticket.slot]) |*entry| entry.queue_nanoseconds = self.started_at -| self.dispatch.queued_at;
                break :blk protocol.owner.requestMetadataOwned(&protocol.streams, ticket, body_token, remote, id.slice(), .{ .roc_host = &self.roc_host, .try_alloc = runtime.tryAllocWithHost }) catch |err| switch (err) {
                    error.UnsupportedMethod, error.InvalidTarget, error.InvalidHeaders => return access_log.Outcome.bad_request,
                    else => return err,
                };
            };
            const semantics = if (request.method == bridge.HttpMethod.head) bridge.ResponseRequestSemantics.head else bridge.ResponseRequestSemantics.regular;
            self.http2_semantics = semantics;
            const writer = @import("effect/response_writer.zig");
            const locals = fiber.currentLocals() orelse unreachable;
            locals.request_execution = .{ .context = self, .apply = requestExecution, .on_decode_exhausted = decodeExhausted, .limit_response = requestExecutionResponse, .limit_trailers = requestExecutionTrailers };
            defer locals.request_execution = null;
            writer.activate(.{ .context = self, .start = startHttp2Stream, .write = writeHttp2Stream, .abort = abortHttp2Stream, .finish = finishHttp2Writer, .route = setHttp2Route, .try_write = tryHttp2Write, .wait = waitHttp2Duplex });
            const answered = bridge.rocHandle(self.shared.model_root.retainForHandle(), request);
            writer.deactivate();
            if (self.http2_stream_attempted) {
                {
                    item.lock.lock();
                    defer item.lock.unlock();
                    if (item.http2) |protocol| {
                        if (protocol.streams.leases.runningStream(ticket) != null) {
                            if (protocol.access[ticket.slot]) |*entry| entry.route.set(answered.route.asSlice());
                        }
                    }
                }
                answered.route.decref(&self.roc_host);
                answered.response.decref(&self.roc_host);
                const sent = if (self.has_http2_stream_head) self.submitHttp2StreamHead() else self.http2_stream_started and self.finishHttp2Stream();
                return if (sent) null else access_log.Outcome.encode_failed;
            }
            defer answered.route.decref(&self.roc_host);
            try self.submitFiniteHttp2(answered.response, answered.route.asSlice());
            return null;
        }

        /// Consumes the Roc response on success, expiry, and transport failure.
        fn submitFiniteHttp2(self: *Self, response: bridge.HttpResponse, route: ?[]const u8) !void {
            const item = &self.shared.handoff.connections[self.dispatch.slot];
            item.lock.lock();
            defer item.lock.unlock();
            const protocol = item.http2 orelse {
                response.decref(&self.roc_host);
                return error.Closed;
            };
            const ticket = self.dispatch.http2.?;
            // Expiry may already have submitted its response while pure Roc
            // computation continued. Its access fields belong to that response.
            if (protocol.streams.leases.runningStream(ticket) != null) {
                if (protocol.access[ticket.slot]) |*entry| {
                    if (route) |value| entry.route.set(value);
                    entry.status = response.status;
                }
            }
            const body_bytes = try protocol.owner.respondOwnedWithDebug(&protocol.streams, ticket, response, &self.roc_host, self.http2_semantics, true);
            if (protocol.access[ticket.slot]) |*entry| entry.body_bytes = body_bytes;
            protocol.terminals[ticket.slot].deinit();
            protocol.deadlines[ticket.slot] = (net.monotonicNanoseconds() catch 0) +| protocol.write_timeout;
            protocol.writing[ticket.slot] = true;
        }

        fn serve(self: *Self) !void {
            if (self.dispatch.http2 != null) return self.serveHttp2();
            const shared = self.shared;
            const handoff = shared.handoff;
            const slot = self.dispatch.slot;
            const item = &handoff.connections[slot];
            const session = self.session;
            const locals = fiber.currentLocals() orelse unreachable;
            locals.client_socket = item.accepted.socket;
            locals.client_watch_replaced = &item.read_watch_replaced;
            session.active_streams = &handoff.active_streams;
            self.watch = .{ .handoff = handoff, .slot = slot };
            session.client_hooks = .{
                .context = @ptrCast(&self.watch),
                .arm = event_loop.ClientWatch.arm,
                .disarm = event_loop.ClientWatch.disarm,
                .restore = event_loop.ClientWatch.restore,
            };
            session.draining = &handoff.draining;
            session.accepted = item.accepted;
            session.reader.records = if (item.records) |*stream| stream else null;
            defer session.reader.records = null;
            session.completed_requests = item.completed_requests;
            {
                const parsed = item.takeParsedHead();
                defer if (parsed) |parser| self.thread.io.recycleParser(parser);
                try session.reader.seedFrom(&item.buffer, &item.length, parsed);
            }

            const outcome = session.handleDispatched(
                &self.host_allocator,
                self.generation,
                shared.model_root,
                &self.roc_host,
                item.prefetch,
            ) catch |err| {
                const environment = self.thread.environment;
                session.discardPendingOutput();
                if (self.heap) |*heap| try environment.releaseStream(heap) else try environment.resetRequest();
                return err;
            };
            // The request's values are released here. The response and every
            // Roc decref complete before; pending output is host-owned and
            // survives. The handler may have waited and gone on on another
            // thread.
            const environment = self.thread.environment;
            if (self.heap) |*heap| {
                try environment.releaseStream(heap);
            } else {
                try environment.resetRequest();
            }
            self.heap = null;

            // Pipelined bytes are kept only for a connection that stays open.
            // Either way the store gives up a buffer grown for a body.
            var keep_alive = outcome == connection.Outcome.reuse;
            if (keep_alive) item.completed_requests = session.completed_requests;
            item.store(if (keep_alive) session.reader.pendingBytes() else &.{}) catch {
                keep_alive = false;
            };
            if (session.takePendingOutput()) |pending| {
                item.output = pending.allocation;
                item.output_length = pending.length;
                item.output_sent = 0;
                item.timeout = pending.deadline;
            }
            if (access_log.enabled() and session.answered) {
                const entry = self.accessEntry();
                item.finishAccess(&entry);
            }
            // The loop closes the connection, after a lingering close, so a
            // response sent while request bytes are unread is not lost to a
            // reset.
            const action = if (keep_alive)
                event_loop.Completion.Action.reuse
            else
                event_loop.Completion.Action.close;
            self.thread.io.complete(.{ .request = self.dispatch, .action = action });
        }
    };
}

/// What `init!` asked for, checked: the process's limits and its threads.
const Settings = struct {
    limits: connection.Limits,
    threads: usize,
};

fn applyListenOptions(base: connection.Limits, options: bridge.ListenOptions) error{StartupFailed}!Settings {
    const threads = try threadCount(options.threads, single_thread_runtime.presence());
    try checkProcesses(options.processes);
    try checkDrainTimeout(options.drain_timeout_milliseconds);
    var limits = try applyLimits(try applyTimeouts(base, options.timeouts), options.limits, threads);
    limits.drain_timeout_milliseconds = options.drain_timeout_milliseconds;
    limits.request_id_source = options.request_id;
    return .{ .limits = limits, .threads = threads };
}

/// The process's threads. An app whose Roc code needs one thread (see
/// `single_thread_runtime`) runs on one: `Auto` falls back to it, and a fixed
/// count above it stops startup rather than run fewer threads than asked.
/// `Auto` warns only for the erased-callable runtime, which an optimized build
/// can link; an interpreter build is for development, and its one thread is
/// documented rather than reported at every start.
fn threadCount(threads: bridge.ListenThreads, presence: single_thread_runtime.Presence) error{StartupFailed}!usize {
    const messages: ?OneThreadMessages = switch (presence) {
        single_thread_runtime.Presence.absent => null,
        single_thread_runtime.Presence.interpreter => oneThreadMessages("the app is built with --opt=interpreter, whose Roc interpreter keeps each call on the thread that started it"),
        single_thread_runtime.Presence.boxy => oneThreadMessages("the app puts a function in a Box, whose Roc runtime is not yet safe on several threads"),
        single_thread_runtime.Presence.unknown => oneThreadMessages("the executable has no readable symbol table, so the app may use a Roc runtime that is not yet safe on several threads"),
    };
    switch (threads) {
        bridge.ListenThreads.auto => {
            const one_thread = messages orelse return worker_count.automatic();
            if (presence != single_thread_runtime.Presence.interpreter) diagnostics.warning(one_thread.auto);
            return 1;
        },
        bridge.ListenThreads.fixed => |count| {
            if (count == 0 or count > worker_count.maximum_threads) {
                diagnostics.startupFailed("Server.Threads.Fixed takes 1 to 256 threads");
                return error.StartupFailed;
            }
            if (messages) |one_thread| {
                if (count > 1) {
                    diagnostics.startupFailed(one_thread.fixed);
                    return error.StartupFailed;
                }
            }
            return count;
        },
    }
}

const OneThreadMessages = struct { auto: []const u8, fixed: []const u8 };

fn oneThreadMessages(comptime reason: []const u8) OneThreadMessages {
    return .{
        .auto = reason ++ "; it runs on one thread per process (raise Server.ListenOptions.processes to use more CPUs)",
        .fixed = reason ++ ": Server.Threads.Fixed must be 1 (raise Server.ListenOptions.processes to use more CPUs)",
    };
}

fn checkProcesses(processes: u16) error{StartupFailed}!void {
    if (processes == 0 or processes > worker_count.maximum) {
        diagnostics.startupFailed("Server.ListenOptions.processes takes 1 to 64");
        return error.StartupFailed;
    }
}

/// A drain of zero would cut every request in flight, which is what the
/// timeout exists to avoid.
fn checkDrainTimeout(milliseconds: u64) error{StartupFailed}!void {
    if (milliseconds == 0 or milliseconds > maximum_drain_timeout_milliseconds) {
        diagnostics.startupFailed("Server.ListenOptions.drain_timeout_milliseconds takes 1 to 3600000 (one hour)");
        return error.StartupFailed;
    }
}

/// A limit for the process: the application's, or `per_thread` for each
/// thread. Zero would answer every request (or stream) 503, so it
/// stops startup.
fn countFor(count: bridge.ListenCount, per_thread: u64, threads: usize, message: []const u8) error{StartupFailed}!u64 {
    return switch (count) {
        bridge.ListenCount.auto => per_thread * threads,
        bridge.ListenCount.fixed => |value| if (value == 0) {
            diagnostics.startupFailed(message);
            return error.StartupFailed;
        } else value,
    };
}

/// Replaces the process's limits with the application's choice. `Auto`
/// gives each thread the per-thread defaults.
fn applyLimits(base: connection.Limits, limits: bridge.ListenLimits, threads: usize) error{StartupFailed}!connection.Limits {
    const defaults = connection.Limits{};
    const streams = try countFor(limits.maximum_streams, defaults.maximum_streams, threads, "Server.Limits.maximum_streams must be at least 1");
    const queued = try countFor(limits.maximum_queued_requests, defaults.maximum_queued_requests, threads, "Server.Limits.maximum_queued_requests must be at least 1");
    const in_progress = try countFor(limits.maximum_requests_in_progress, defaults.maximum_requests_in_progress, threads, "Server.Limits.maximum_requests_in_progress must be at least 1");
    const connections = try countFor(limits.maximum_connections, defaults.maximum_connections, threads, "Server.Limits.maximum_connections takes 1 to 65536 for each thread");
    if (connections > @as(u64, event_loop.largest_maximum_connections) * threads) {
        diagnostics.startupFailed("Server.Limits.maximum_connections takes 1 to 65536 for each thread");
        return error.StartupFailed;
    }
    try checkTimeoutMilliseconds(limits.queue_timeout_milliseconds, "Server.Limits.queue_timeout_milliseconds" ++ timeout_range);
    switch (limits.request_memory) {
        MemoryLimit.auto => {},
        MemoryLimit.bytes => |bytes| if (bytes == 0) {
            diagnostics.startupFailed("Server.MemoryLimit.Bytes must be at least 1");
            return error.StartupFailed;
        },
    }
    var applied = base;
    applied.http2_execution_nanoseconds = try executionNanoseconds(limits.http2_execution_milliseconds);
    applied.maximum_streams = std.math.cast(usize, streams) orelse std.math.maxInt(usize);
    applied.maximum_queued_requests = std.math.cast(usize, queued) orelse std.math.maxInt(usize);
    applied.queue_timeout_milliseconds = limits.queue_timeout_milliseconds;
    applied.maximum_requests_in_progress = std.math.cast(usize, in_progress) orelse std.math.maxInt(usize);
    applied.maximum_connections = @intCast(connections);
    applied.request_memory_bytes = switch (limits.request_memory) {
        MemoryLimit.auto => null,
        MemoryLimit.bytes => |bytes| bytes,
    };
    applied.maximum_body_bytes = limits.maximum_body_bytes;
    applied.maximum_streamed_body_bytes = limits.maximum_streamed_body_bytes orelse std.math.maxInt(u64);
    return applied;
}

const timeout_range = " must be at least 1 millisecond and at most {d} milliseconds";

// Queue and HTTP/2 timers convert these durations to u64 nanoseconds.
fn checkTimeoutMilliseconds(value: u64, comptime message: []const u8) error{StartupFailed}!void {
    const maximum = std.math.maxInt(u64) / std.time.ns_per_ms;
    if (value == 0 or value > maximum) {
        diagnostics.startupFailed(std.fmt.comptimePrint(message, .{maximum}));
        return error.StartupFailed;
    }
}

fn executionNanoseconds(milliseconds: ?u64) error{StartupFailed}!?u64 {
    const value = milliseconds orelse return null;
    try checkTimeoutMilliseconds(value, "Server.ExecutionLimit.Milliseconds takes 1 to {d}");
    return value * std.time.ns_per_ms;
}

test "HTTP/2 execution duration validates both millisecond boundaries" {
    try std.testing.expectEqual(@as(?u64, null), try executionNanoseconds(null));
    const maximum = std.math.maxInt(u64) / std.time.ns_per_ms;
    for ([_]u64{ 1, 2, maximum - 1, maximum }) |value| {
        try std.testing.expectEqual(@as(?u64, value * std.time.ns_per_ms), try executionNanoseconds(value));
    }
    for ([_]u64{ 0, maximum + 1, std.math.maxInt(u64) }) |value| {
        try std.testing.expectError(error.StartupFailed, executionNanoseconds(value));
    }
}

/// Validates all connection timeouts before any listener starts.
fn applyTimeouts(
    base: connection.Limits,
    timeouts: bridge.Timeouts,
) error{StartupFailed}!connection.Limits {
    inline for (@typeInfo(bridge.Timeouts).@"struct".field_names) |field| {
        try checkTimeoutMilliseconds(@field(timeouts, field), "every Server.Timeouts value" ++ timeout_range);
    }
    var limits = base;
    limits.initial_request_timeout_milliseconds = timeouts.initial_request_milliseconds;
    limits.keep_alive_idle_timeout_milliseconds = timeouts.keep_alive_idle_milliseconds;
    limits.request_head_timeout_milliseconds = timeouts.request_head_milliseconds;
    limits.request_body_timeout_milliseconds = timeouts.request_body_milliseconds;
    limits.response_write_timeout_milliseconds = timeouts.response_write_milliseconds;
    return limits;
}

fn initializeApplication(
    host_allocator: *HostAllocator,
    roc_host: *bridge.RocHost,
) ConnectionError!bridge.Application {
    allocator_context.setCurrent(.{
        .host_allocator = host_allocator,
        .domain = Domain.persistent,
        .generation = 0,
    });
    defer allocator_context.clearCurrent();

    const result = bridge.rocInit();
    return switch (result.tag) {
        bridge.InitResultTag.Ok => try bridge.Application.initOwned(
            result.payload_ok(),
            roc_host,
        ),
        bridge.InitResultTag.Err => {
            const message = result.payload_err();
            diagnostics.startupFailed(message.asSlice());
            message.decref(roc_host);
            return error.StartupFailed;
        },
    };
}

fn deinitializeModel(
    model_root: *bridge.ModelRoot,
    host_allocator: *HostAllocator,
    generation: usize,
) void {
    allocator_context.setCurrent(.{
        .host_allocator = host_allocator,
        .domain = Domain.persistent,
        .generation = generation,
    });
    defer allocator_context.clearCurrent();
    model_root.deinit();
}

test "application timeouts replace only the timeout limits" {
    const base = connection.Limits{ .unread_body_maximum_bytes = 7 };
    const applied = try applyTimeouts(base, .{
        .initial_request_milliseconds = 1,
        .keep_alive_idle_milliseconds = 75_000,
        .request_head_milliseconds = 3,
        .request_body_milliseconds = 4,
        .response_write_milliseconds = 5,
    });
    try std.testing.expectEqual(@as(u64, 1), applied.initial_request_timeout_milliseconds);
    try std.testing.expectEqual(@as(u64, 75_000), applied.keep_alive_idle_timeout_milliseconds);
    try std.testing.expectEqual(@as(u64, 3), applied.request_head_timeout_milliseconds);
    try std.testing.expectEqual(@as(u64, 4), applied.request_body_timeout_milliseconds);
    try std.testing.expectEqual(@as(u64, 5), applied.response_write_timeout_milliseconds);
    try std.testing.expectEqual(@as(usize, 7), applied.unread_body_maximum_bytes);
}

test "each connection timeout must fit in nanoseconds and be positive" {
    const valid = bridge.Timeouts{
        .initial_request_milliseconds = 1,
        .keep_alive_idle_milliseconds = 1,
        .request_head_milliseconds = 1,
        .request_body_milliseconds = 1,
        .response_write_milliseconds = 1,
    };
    const maximum = std.math.maxInt(u64) / std.time.ns_per_ms;
    inline for (@typeInfo(bridge.Timeouts).@"struct".field_names) |field| {
        var timeouts = valid;
        for ([_]u64{ 1, 2, maximum - 1, maximum }) |value| {
            @field(timeouts, field) = value;
            _ = try applyTimeouts(.{}, timeouts);
        }
        for ([_]u64{ 0, maximum + 1, std.math.maxInt(u64) }) |value| {
            @field(timeouts, field) = value;
            try std.testing.expectError(error.StartupFailed, applyTimeouts(.{}, timeouts));
        }
    }
}

test "every limit is at least 1 and replaces only itself" {
    const base = connection.Limits{ .unread_body_maximum_bytes = 7 };
    const valid = bridge.ListenLimits{
        .maximum_streams = bridge.ListenCount.auto,
        .maximum_queued_requests = bridge.ListenCount.auto,
        .queue_timeout_milliseconds = 5_000,
        .maximum_requests_in_progress = bridge.ListenCount.auto,
        .maximum_connections = bridge.ListenCount.auto,
        .request_memory = MemoryLimit.auto,
        .maximum_body_bytes = 2 * 1024 * 1024,
        .maximum_streamed_body_bytes = null,
    };
    inline for (.{ "maximum_streams", "maximum_queued_requests", "maximum_requests_in_progress" }) |field| {
        var zero = valid;
        @field(zero, field) = .{ .fixed = 0 };
        try std.testing.expectError(error.StartupFailed, applyLimits(base, zero, 1));
        for ([_]u64{ 1, 2, 64 }) |value| {
            var limits = valid;
            @field(limits, field) = .{ .fixed = value };
            const applied = try applyLimits(base, limits, 4);
            try std.testing.expectEqual(value, @as(u64, @intCast(@field(applied, field))));
            try std.testing.expectEqual(@as(usize, 7), applied.unread_body_maximum_bytes);
        }
    }
    // The queue duration is converted to nanoseconds before checking admission.
    const maximum = std.math.maxInt(u64) / std.time.ns_per_ms;
    var queued = valid;
    for ([_]u64{ 1, 2, maximum - 1, maximum }) |value| {
        queued.queue_timeout_milliseconds = value;
        try std.testing.expectEqual(value, (try applyLimits(base, queued, 1)).queue_timeout_milliseconds);
    }
    for ([_]u64{ 0, maximum + 1, std.math.maxInt(u64) }) |value| {
        queued.queue_timeout_milliseconds = value;
        try std.testing.expectError(error.StartupFailed, applyLimits(base, queued, 1));
    }
    // Up to 65,536 connections for each thread.
    for ([_]u64{ 0, 65_537 }) |value| {
        var connections = valid;
        connections.maximum_connections = .{ .fixed = value };
        try std.testing.expectError(error.StartupFailed, applyLimits(base, connections, 1));
    }
    var largest = valid;
    largest.maximum_connections = .{ .fixed = 131_072 };
    try std.testing.expectEqual(@as(u32, 131_072), (try applyLimits(base, largest, 2)).maximum_connections);
    var unbounded = valid;
    unbounded.maximum_streams = .{ .fixed = std.math.maxInt(u64) };
    try std.testing.expectEqual(std.math.cast(usize, std.math.maxInt(u64)) orelse std.math.maxInt(usize), (try applyLimits(base, unbounded, 1)).maximum_streams);
}

test "Auto limits give each thread the per-thread defaults" {
    const valid = bridge.ListenLimits{
        .maximum_streams = bridge.ListenCount.auto,
        .maximum_queued_requests = bridge.ListenCount.auto,
        .queue_timeout_milliseconds = 5_000,
        .maximum_requests_in_progress = bridge.ListenCount.auto,
        .maximum_connections = bridge.ListenCount.auto,
        .request_memory = MemoryLimit.auto,
        .maximum_body_bytes = 2 * 1024 * 1024,
        .maximum_streamed_body_bytes = null,
    };
    const applied = try applyLimits(.{}, valid, 8);
    try std.testing.expectEqual(@as(usize, 64 * 8), applied.maximum_streams);
    try std.testing.expectEqual(@as(usize, 1024 * 8), applied.maximum_queued_requests);
    try std.testing.expectEqual(@as(usize, 1024 * 8), applied.maximum_requests_in_progress);
    try std.testing.expectEqual(@as(u32, 4096 * 8), applied.maximum_connections);
}

test "threads take 1 to 256 and processes 1 to 64" {
    _ = try threadCount(bridge.ListenThreads.auto, single_thread_runtime.Presence.absent);
    for ([_]u16{ 1, 2, 255, 256 }) |count| try std.testing.expectEqual(@as(usize, count), try threadCount(.{ .fixed = count }, single_thread_runtime.Presence.absent));
    for ([_]u16{ 0, 257, std.math.maxInt(u16) }) |count| {
        try std.testing.expectError(error.StartupFailed, threadCount(.{ .fixed = count }, single_thread_runtime.Presence.absent));
    }
    for ([_]u16{ 1, 64 }) |count| try checkProcesses(count);
    for ([_]u16{ 0, 65 }) |count| try std.testing.expectError(error.StartupFailed, checkProcesses(count));
}

test "an app on a runtime that needs one thread runs on one" {
    for ([_]single_thread_runtime.Presence{
        single_thread_runtime.Presence.interpreter,
        single_thread_runtime.Presence.boxy,
        single_thread_runtime.Presence.unknown,
    }) |presence| {
        try std.testing.expectEqual(@as(usize, 1), try threadCount(bridge.ListenThreads.auto, presence));
        try std.testing.expectEqual(@as(usize, 1), try threadCount(.{ .fixed = 1 }, presence));
        try std.testing.expectError(error.StartupFailed, threadCount(.{ .fixed = 2 }, presence));
    }
}

test "drain timeouts from 1 ms to one hour are accepted" {
    for ([_]u64{ 1, 2, 20_000, 3_599_999, 3_600_000 }) |value| try checkDrainTimeout(value);
    for ([_]u64{ 0, 3_600_001, std.math.maxInt(u64) }) |value| {
        try std.testing.expectError(error.StartupFailed, checkDrainTimeout(value));
    }
}

test {
    _ = worker_count;
    _ = fiber;
    _ = fiber_wait;
    _ = scheduler_module;
}
