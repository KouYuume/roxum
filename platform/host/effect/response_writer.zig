//! `ResponseWriter`: the body a handler writes as it goes. While a
//! request's Roc code runs, its protocol adapter is the sink: `start!` sends the
//! head and `write!` the parts of the body. The handle lives in the
//! request fiber's `Locals`, so it follows the fiber to another thread.
const std = @import("std");
const abi = @import("../roc_platform_abi.zig");
const allocator_context = @import("../allocator/context.zig");
const fiber = @import("../fiber.zig");
const runtime = @import("../runtime.zig");

/// Request-scoped protocol operations for an output writer.
pub const Sink = struct {
    context: *anyopaque,
    /// Sends the head from the response's status and headers; false when
    /// the stream did not start (the host has answered or the client is
    /// gone). Does not take the response or the bytes: while the body is
    /// quiet for `keep_alive_milliseconds` (0 for never), `keep_alive_bytes`
    /// are written. With `ends_on_drain`, a drain ends the body. A
    /// known `content_length` is sent instead of chunked framing.
    /// With `gzip_body`, the parts are gzip-compressed as they go.
    start: *const fn (context: *anyopaque, response: *const abi.HttpResponse, keep_alive_milliseconds: u64, keep_alive_bytes: []const u8, ends_on_drain: bool, content_length: ?u64, gzip_body: bool) bool,
    /// Writes the next part; false when the stream is over.
    write: *const fn (context: *anyopaque, bytes: []const u8) bool,
    /// Aborts the body without writing a successful terminator.
    abort: *const fn (context: *anyopaque) void,
    finish: ?*const fn (*anyopaque, []const abi.HttpResponseHeader) u8 = null,
    try_write: ?*const fn (*anyopaque, []const u8) u8 = null,
    wait: ?*const fn (*anyopaque, u8) u8 = null,
    route: ?*const fn (*anyopaque, []const u8) void = null,
};

pub const Active = struct {
    token: u64,
    sink: Sink,
    started: bool = false,
    finished: bool = false,
    pending_input: ?*const Input = null,
};

// The sink borrows these values from the hosted call's frame, which remains
// live across waits. Cancellation drops its ownership before abandoning the frame.
const Input = union(enum) {
    bytes: abi.RocListWith(u8, false),
    trailers: abi.RocList(abi.HttpResponseHeader),

    fn hold(self: *const Input) void {
        if (slot().*) |*active| {
            std.debug.assert(active.pending_input == null);
            active.pending_input = self;
        }
    }

    fn release(self: *const Input) void {
        if (slot().*) |*active| {
            std.debug.assert(active.pending_input == self);
            active.pending_input = null;
        }
        var roc_host = rocHost();
        switch (self.*) {
            Input.bytes => |bytes| bytes.decref(&roc_host),
            Input.trailers => |trailers| abi.decrefListOfHttpResponseHeader(trailers, &roc_host),
        }
    }
};

pub fn releaseCancelledInput() void {
    const active = &(slot().* orelse return);
    if (active.pending_input) |input| input.release();
}

/// The active sink of code off a fiber, as in tests.
threadlocal var thread_active: ?Active = null;
/// Unique in the process, so a handle from an earlier request never
/// matches, whichever thread runs it.
var next_token = std.atomic.Value(u64).init(1);

fn slot() *?Active {
    if (fiber.currentLocals()) |locals| return &locals.response;
    return &thread_active;
}

pub fn activate(sink: Sink) void {
    const place = slot();
    std.debug.assert(place.* == null);
    place.* = .{ .token = 0, .sink = sink };
}

pub fn deactivate() void {
    const place = slot();
    std.debug.assert(place.* != null);
    place.* = null;
}

/// `content_length` is the body's length, or the largest `U64` when it is
/// not known. With `gzip_body`, the body is gzip-compressed as it goes.
pub fn hostedStreamStart(response: abi.HttpResponse, keep_alive_milliseconds: u64, keep_alive_bytes: abi.RocListWith(u8, false), ends_on_drain: bool, content_length: u64, gzip_body: bool, route: abi.RocStr) callconv(std.builtin.CallingConvention.c) u64 {
    var roc_host = rocHost();
    defer response.decref(&roc_host);
    defer route.decref(&roc_host);
    defer keep_alive_bytes.decref(&roc_host);
    const place = slot();
    const current = &(place.* orelse return 0);
    // One stream per request.
    if (current.started) return 0;
    current.started = true;
    // Buffered responses never publish a stream capability or contend for its counter.
    var token = next_token.fetchAdd(1, std.builtin.AtomicOrder.monotonic);
    if (token == 0) token = next_token.fetchAdd(1, std.builtin.AtomicOrder.monotonic);
    current.token = token;
    if (current.sink.route) |set_route| set_route(current.sink.context, route.asSlice());
    if (!current.sink.start(current.sink.context, &response, keep_alive_milliseconds, keep_alive_bytes.items(), ends_on_drain, if (content_length == std.math.maxInt(u64)) null else content_length, gzip_body)) return 0;
    return current.token;
}

pub fn hostedStreamWrite(token: u64, bytes: abi.RocListWith(u8, false)) callconv(std.builtin.CallingConvention.c) bool {
    const input = Input{ .bytes = bytes };
    input.hold();
    defer input.release();
    return write(token, bytes.items());
}

/// Writes the next part of the request's body, as `hostedStreamWrite` does,
/// from host memory, such as a part of a file.
pub fn write(token: u64, bytes: []const u8) bool {
    if (token == 0) return false;
    const current = slot().* orelse return false;
    if (current.token != token or current.finished) return false;
    return current.sink.write(current.sink.context, bytes);
}

/// 0 accepted, 1 unavailable, 2 pending, 3 closed, 4 invalid, 5 too large.
/// A pending operation retains no bytes.
pub fn hostedStreamTryWrite(token: u64, bytes: abi.RocListWith(u8, false)) callconv(std.builtin.CallingConvention.c) u8 {
    const input = Input{ .bytes = bytes };
    input.hold();
    defer input.release();
    return tryWrite(token, bytes.items());
}

pub fn tryWrite(token: u64, bytes: []const u8) u8 {
    const current = slot().* orelse return 1;
    if (token == 0 or current.token != token or !current.started or current.finished) return 4;
    const operation = current.sink.try_write orelse return 1;
    return operation(current.sink.context, bytes);
}

/// 1 readable, 2 writable, 3 both; 0 unavailable, 4 invalid, 5 closed.
pub fn hostedStreamWait(token: u64, body_token: u64, interest: u8) callconv(std.builtin.CallingConvention.c) u8 {
    const current = slot().* orelse return 0;
    if (token == 0 or current.token != token or !current.started or current.finished or
        !@import("body.zig").matches(body_token) or interest == 0 or interest > 3) return 4;
    const operation = current.sink.wait orelse return 0;
    return operation(current.sink.context, interest);
}

pub fn hostedStreamFinish(token: u64, trailers: abi.RocList(abi.HttpResponseHeader)) callconv(std.builtin.CallingConvention.c) u8 {
    const input = Input{ .trailers = trailers };
    input.hold();
    defer input.release();
    const current = &(slot().* orelse return 1);
    if (token == 0 or current.token != token or !current.started or current.finished) return 4;
    const finish = current.sink.finish orelse return 1;
    const result = finish(current.sink.context, trailers.items());
    if (result == 0) current.finished = true;
    return result;
}

pub fn hostedStreamAbort(token: u64) callconv(std.builtin.CallingConvention.c) void {
    abort(token);
}

pub fn abort(token: u64) void {
    const current = &(slot().* orelse return);
    if (current.token != token or !current.started or current.finished) return;
    current.finished = true;
    current.sink.abort(current.sink.context);
}

fn rocHost() abi.RocHost {
    const context = allocator_context.current() orelse @panic("allocator context is not set");
    return runtime.makeRocHost(@ptrCast(context.host_allocator));
}

test "stream capabilities reject zero, repeated starts, and previous requests" {
    const Mock = struct {
        writes: usize = 0,
        fn start(_: *anyopaque, _: *const abi.HttpResponse, _: u64, _: []const u8, _: bool, _: ?u64, _: bool) bool {
            return true;
        }
        fn writeBytes(context: *anyopaque, _: []const u8) bool {
            const self: *@This() = @ptrCast(@alignCast(context));
            self.writes += 1;
            return true;
        }
        fn abortStream(_: *anyopaque) void {}
        fn begin() u64 {
            var response = std.mem.zeroes(abi.HttpResponse);
            response.status = 200;
            return hostedStreamStart(response, 0, abi.RocListWith(u8, false).empty(), false, 0, false, std.mem.zeroes(abi.RocStr));
        }
    };
    const allocator = @import("../allocator/host_allocator.zig");
    var memory = allocator.HostAllocator{
        .persistent_allocator = std.testing.allocator,
        .request_allocator = std.testing.allocator,
    };
    allocator_context.setCurrent(.{ .host_allocator = &memory, .domain = allocator.Domain.request, .generation = 1 });
    defer allocator_context.clearCurrent();
    var mock = Mock{};
    const sink = Sink{ .context = &mock, .start = Mock.start, .write = Mock.writeBytes, .abort = Mock.abortStream };
    activate(sink);
    try std.testing.expect(!write(0, "before start"));
    const first = Mock.begin();
    try std.testing.expect(first != 0);
    try std.testing.expectEqual(@as(u8, 1), hostedStreamFinish(first, std.mem.zeroes(abi.RocList(abi.HttpResponseHeader))));
    try std.testing.expectEqual(@as(u8, 4), hostedStreamFinish(0, std.mem.zeroes(abi.RocList(abi.HttpResponseHeader))));
    try std.testing.expectEqual(@as(u64, 0), Mock.begin());
    try std.testing.expect(write(first, "active stream"));
    deactivate();
    try std.testing.expect(!write(first, "after cleanup"));
    activate(sink);
    defer deactivate();
    try std.testing.expect(!write(first, "next request before start"));
    const second = Mock.begin();
    try std.testing.expect(second != 0 and second != first);
    try std.testing.expect(!write(first, "stale capability"));
    try std.testing.expect(write(second, "next stream"));
    try std.testing.expectEqual(@as(usize, 2), mock.writes);
}

test "duplex effects validate both capabilities and interests before calling transport" {
    const body = @import("body.zig");
    const Mock = struct {
        calls: usize = 0,
        result: u8 = 2,
        fn start(_: *anyopaque, _: *const abi.HttpResponse, _: u64, _: []const u8, _: bool, _: ?u64, _: bool) bool {
            return true;
        }
        fn writeBytes(_: *anyopaque, _: []const u8) bool {
            return true;
        }
        fn abortStream(_: *anyopaque) void {}
        fn tryBytes(ptr: *anyopaque, _: []const u8) u8 {
            const self: *@This() = @ptrCast(@alignCast(ptr));
            self.calls += 1;
            return self.result;
        }
        fn wait(ptr: *anyopaque, interest: u8) u8 {
            const self: *@This() = @ptrCast(@alignCast(ptr));
            self.calls += 1;
            return interest;
        }
        fn read(_: *anyopaque, _: u64, _: bool) abi.HostBodyRequestRead {
            unreachable;
        }
        fn limit(_: *anyopaque, _: u64, _: bool) void {}
    };
    var mock = Mock{};
    activate(.{ .context = &mock, .start = Mock.start, .write = Mock.writeBytes, .abort = Mock.abortStream });
    defer deactivate();
    const body_token = body.activateReader(.{ .context = &mock, .read = Mock.read, .limit = Mock.limit });
    defer body.deactivate();
    const current = &(slot().* orelse unreachable);
    current.token = 17;
    current.started = true;
    try std.testing.expectEqual(@as(u8, 1), tryWrite(17, "unsupported"));
    try std.testing.expectEqual(@as(u8, 0), hostedStreamWait(17, body_token, 3));
    current.sink.try_write = Mock.tryBytes;
    current.sink.wait = Mock.wait;
    for ([_]u64{ 0, 16, 18 }) |token| {
        try std.testing.expectEqual(@as(u8, 4), tryWrite(token, "invalid"));
        try std.testing.expectEqual(@as(u8, 4), hostedStreamWait(token, body_token, 3));
    }
    for ([_]u8{ 0, 4, 255 }) |interest| {
        try std.testing.expectEqual(@as(u8, 4), hostedStreamWait(17, body_token, interest));
    }
    try std.testing.expectEqual(@as(u8, 4), hostedStreamWait(17, 0, 3));
    try std.testing.expectEqual(@as(u8, 4), hostedStreamWait(17, body_token + 1, 3));
    try std.testing.expectEqual(@as(usize, 0), mock.calls);
    for ([_]u8{ 1, 2, 3 }) |interest| {
        try std.testing.expectEqual(interest, hostedStreamWait(17, body_token, interest));
    }
    // Pending/accepted/errors preserve the adapter's result.
    for ([_]u8{ 0, 2, 3, 4, 5 }) |result| {
        mock.result = result;
        try std.testing.expectEqual(result, tryWrite(17, "bytes"));
    }
    try std.testing.expectEqual(@as(usize, 8), mock.calls);
    current.finished = true;
    try std.testing.expectEqual(@as(u8, 4), tryWrite(17, "after finish"));
    try std.testing.expectEqual(@as(u8, 4), hostedStreamWait(17, body_token, 3));
    try std.testing.expectEqual(@as(usize, 8), mock.calls);
}

test "writer inputs release persistent ownership on return or cancellation" {
    const allocator = @import("../allocator/host_allocator.zig");
    const Operation = enum { write, try_write, finish };
    const Probe = struct {
        memory: allocator.HostAllocator,
        operation: Operation,
        cancel: bool,
        returned: bool = false,
        model_bytes: ?abi.RocListWith(u8, false) = null,

        const payload = "a heap-backed persistent application value";

        fn complete(context: *anyopaque, bytes: []const u8) void {
            const self: *@This() = @ptrCast(@alignCast(context));
            if (self.operation != Operation.try_write) fiber.suspendCurrent();
            std.debug.assert(std.mem.eql(u8, bytes, payload));
            if (self.cancel) {
                const wait = @import("../fiber_wait.zig");
                if (self.operation == Operation.try_write) wait.cancelCurrent();
                fiber.current().?.stop.store(fiber.Stop.client_gone, std.builtin.AtomicOrder.release);
                wait.stopIfStreamEnds();
            }
        }

        fn writeBytes(context: *anyopaque, bytes: []const u8) bool {
            complete(context, bytes);
            return true;
        }

        fn tryBytes(context: *anyopaque, bytes: []const u8) u8 {
            complete(context, bytes);
            return 2;
        }

        fn finish(context: *anyopaque, trailers: []const abi.HttpResponseHeader) u8 {
            complete(context, trailers[0].value.asSlice());
            return 0;
        }

        fn start(target: *fiber.Fiber) void {
            const self: *@This() = @ptrCast(@alignCast(target.userdata.?));
            activate(.{ .context = self, .start = unusedStart, .abort = unusedAbort, .write = writeBytes, .try_write = tryBytes, .finish = finish });
            const active = &slot().*.?;
            active.started = true;
            active.token = 1;
            allocator_context.setCurrent(.{ .host_allocator = &self.memory, .domain = allocator.Domain.persistent, .generation = 0 });
            var host = rocHost();
            switch (self.operation) {
                Operation.write, Operation.try_write => {
                    const bytes = abi.RocListWith(u8, false).fromSlice(payload, &host);
                    // A model can keep its own reference while a handler writes the bytes.
                    if (self.operation == Operation.write) {
                        bytes.incref(1);
                        self.model_bytes = bytes;
                    }
                    self.enterRequest();
                    if (self.operation == Operation.write) {
                        std.debug.assert(hostedStreamWrite(1, bytes));
                    } else {
                        std.debug.assert(hostedStreamTryWrite(1, bytes) == 2);
                    }
                },
                Operation.finish => {
                    const header = abi.HttpResponseHeader{ .name = abi.RocStr.fromSlice("example", &host), .value = abi.RocStr.fromSlice(payload, &host) };
                    self.enterRequest();
                    const trailers = abi.RocList(abi.HttpResponseHeader).fromSlice(&.{header}, &host);
                    std.debug.assert(hostedStreamFinish(1, trailers) == 0);
                },
            }
            self.returned = true;
        }

        fn enterRequest(self: *@This()) void {
            allocator_context.clearCurrent();
            allocator_context.setCurrent(.{ .host_allocator = &self.memory, .domain = allocator.Domain.request, .generation = 1 });
        }
        fn unusedStart(_: *anyopaque, _: *const abi.HttpResponse, _: u64, _: []const u8, _: bool, _: ?u64, _: bool) bool {
            unreachable;
        }
        fn unusedAbort(_: *anyopaque) void {
            unreachable;
        }
    };

    for ([_]Operation{ Operation.write, Operation.try_write, Operation.finish }) |operation| {
        for ([_]bool{ false, true }) |cancel| {
            var probe = Probe{ .memory = .{ .persistent_allocator = std.testing.allocator, .request_allocator = std.testing.allocator }, .operation = operation, .cancel = cancel };
            const target = try fiber.Fiber.create();
            defer target.destroy();
            target.prepare(Probe.start, &probe);
            fiber.resumeFiber(target);
            if (operation != Operation.try_write) {
                try std.testing.expect(!target.finished);
                fiber.resumeFiber(target);
            }
            try std.testing.expect(target.finished);
            try std.testing.expectEqual(cancel, target.cancelled);
            try std.testing.expectEqual(!cancel, probe.returned);
            try std.testing.expect(target.locals.response.?.pending_input == null);
            if (probe.model_bytes) |bytes| {
                allocator_context.setCurrent(.{ .host_allocator = &probe.memory, .domain = allocator.Domain.persistent, .generation = 0 });
                defer allocator_context.clearCurrent();
                var host = rocHost();
                defer bytes.decref(&host);
                try std.testing.expect(bytes.isUnique());
                try std.testing.expectEqualStrings(Probe.payload, bytes.items());
            }
        }
    }
}
