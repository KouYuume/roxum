//! Delivers the supervisor's drain and stop requests to a worker's event
//! loop. The worker ignores SIGTERM and SIGINT, which a process
//! manager may send to every process of the group at once; the supervisor
//! alone turns them into SIGUSR1 (drain) and, for a second one, SIGUSR2
//! (stop now). The handlers record pending requests and wake the loop through
//! a nonblocking pipe.
const std = @import("std");
const diagnostics = @import("diagnostics.zig");
const errno = @import("net/errno.zig");

pub const drain_signal = std.posix.SIG.USR1;
pub const stop_signal = std.posix.SIG.USR2;

var pipe_fds: [2]c_int = .{ -1, -1 };

/// Creates the pipe; the loop watches `readEnd()`.
pub fn init() error{PipeFailed}!void {
    var fds: [2]c_int = undefined;
    if (std.c.pipe(&fds) != 0) return error.PipeFailed;
    errdefer for (fds) |fd| {
        _ = std.c.close(fd);
    };
    for (fds) |fd| {
        const flags = std.c.fcntl(fd, std.c.F.GETFL);
        if (flags < 0 or std.c.fcntl(fd, std.c.F.SETFL, flags | @as(c_int, @bitCast(std.c.O{ .NONBLOCK = true }))) < 0) return error.PipeFailed;
        if (std.c.fcntl(fd, std.c.F.SETFD, @as(c_int, std.c.FD_CLOEXEC)) < 0) return error.PipeFailed;
    }
    // The write end last: the handlers check it to tell whether the loop
    // watches yet.
    pipe_fds[0] = fds[0];
    @atomicStore(c_int, &pipe_fds[1], fds[1], std.builtin.AtomicOrder.release);
}

pub fn readEnd() c_int {
    return pipe_fds[0];
}

const drain_bit: u32 = 1;
const stop_bit: u32 = 2;
var pending = std.atomic.Value(u32).init(0);

pub const Requests = struct { drain: bool = false, stop: bool = false };

/// Empties the pipe after the loop saw it readable.
pub fn consume() Requests {
    var buffer: [16]u8 = undefined;
    while (true) {
        const count = std.c.read(pipe_fds[0], &buffer, buffer.len);
        if (count > 0) continue;
        if (count < 0 and errno.lastError() == std.c.E.INTR) continue;
        break;
    }
    // Empty the pipe first. A request arriving after the swap must leave a
    // wake for the next poll, even when this call consumed an earlier wake.
    const bits = pending.swap(0, std.builtin.AtomicOrder.acq_rel);
    return .{ .drain = bits & drain_bit != 0, .stop = bits & stop_bit != 0 };
}

pub fn handleDrain(_: std.posix.SIG) callconv(std.builtin.CallingConvention.c) void {
    notify(drain_bit);
}

pub fn handleStop(_: std.posix.SIG) callconv(std.builtin.CallingConvention.c) void {
    notify(stop_bit);
}

/// Takes ownership of the read end and asks for a drain when the supervisor is gone. A thread waits
/// on a pipe whose write end only the supervisor holds, so the end of the
/// supervisor, even by SIGKILL, ends the pipe. Without this a worker would go on
/// serving with nothing to restart it, and it ignores SIGTERM.
pub fn watchSupervisor(read_end: c_int) void {
    const thread = std.Thread.spawn(.{}, waitForSupervisorEnd, .{read_end}) catch {
        _ = std.c.close(read_end);
        diagnostics.warning("a process could not watch its supervisor; it will outlive a supervisor that is killed");
        return;
    };
    thread.detach();
}

fn waitForSupervisorEnd(read_end: c_int) void {
    defer _ = std.c.close(read_end);
    var byte: [1]u8 = undefined;
    while (std.c.read(read_end, &byte, 1) != 0) {
        // The supervisor never writes. The drain and stop signals may land here.
        if (errno.lastError() != std.c.E.INTR) break;
    }
    diagnostics.warning("the supervisor is gone; this process is draining and will exit");
    notify(drain_bit);
}

/// Before the loop watches the pipe the worker has no connections (it is
/// still starting), so it ends at once.
fn notify(bit: u32) void {
    const write_end = @atomicLoad(c_int, &pipe_fds[1], std.builtin.AtomicOrder.acquire);
    if (write_end < 0) std.c._exit(0);
    if (pending.fetchOr(bit, std.builtin.AtomicOrder.acq_rel) != 0) return;
    const saved_errno = std.c._errno().*;
    defer std.c._errno().* = saved_errno;
    // A full pipe is already readable. The request itself lives in pending.
    while (std.c.write(write_end, "w", 1) < 0 and errno.lastError() == std.c.E.INTR) {}
}

test "worker notifications distinguish drain and stop requests" {
    try init();
    defer {
        _ = std.c.close(pipe_fds[0]);
        _ = std.c.close(pipe_fds[1]);
        pipe_fds = .{ -1, -1 };
    }
    try std.testing.expectEqual(Requests{}, consume());
    handleDrain(drain_signal);
    try std.testing.expectEqual(Requests{ .drain = true }, consume());
    handleDrain(drain_signal);
    handleStop(stop_signal);
    try std.testing.expectEqual(Requests{ .drain = true, .stop = true }, consume());
    try std.testing.expectEqual(Requests{}, consume());
}

test "a full wake pipe preserves stop requests and the interrupted errno" {
    try init();
    defer {
        _ = std.c.close(pipe_fds[0]);
        _ = std.c.close(pipe_fds[1]);
        pipe_fds = .{ -1, -1 };
    }
    const bytes: [256]u8 = @splat(0);
    while (std.c.write(pipe_fds[1], &bytes, bytes.len) > 0) {}
    while (std.c.write(pipe_fds[1], "w", 1) > 0) {}
    try std.testing.expectEqual(std.c.E.AGAIN, errno.lastError());
    const saved_errno = std.c._errno().*;
    defer std.c._errno().* = saved_errno;
    std.c._errno().* = @backingInt(std.c.E.INVAL);
    handleStop(stop_signal);
    try std.testing.expectEqual(std.c.E.INVAL, errno.lastError());
    handleDrain(drain_signal);
    try std.testing.expectEqual(Requests{ .drain = true, .stop = true }, consume());
    var fds = [_]std.c.pollfd{.{ .fd = readEnd(), .events = std.c.POLL.IN, .revents = 0 }};
    try std.testing.expectEqual(@as(c_int, 0), std.c.poll(&fds, 1, 0));
    handleStop(stop_signal);
    try std.testing.expectEqual(@as(c_int, 1), std.c.poll(&fds, 1, 0));
    try std.testing.expect(fds[0].revents & std.c.POLL.IN != 0);
    try std.testing.expectEqual(Requests{ .stop = true }, consume());
}

test "the end of the supervisor's pipe asks for a drain" {
    try init();
    defer {
        _ = std.c.close(pipe_fds[0]);
        _ = std.c.close(pipe_fds[1]);
        pipe_fds = .{ -1, -1 };
    }
    var supervisor: [2]c_int = undefined;
    try std.testing.expectEqual(@as(c_int, 0), std.c.pipe(&supervisor));
    const watcher = std.Thread.spawn(.{}, waitForSupervisorEnd, .{supervisor[0]}) catch |err| {
        _ = std.c.close(supervisor[0]);
        _ = std.c.close(supervisor[1]);
        return err;
    };
    _ = std.c.close(supervisor[1]);
    watcher.join();
    try std.testing.expectEqual(@as(c_int, -1), std.c.fcntl(supervisor[0], std.c.F.GETFD));
    try std.testing.expectEqual(std.c.E.BADF, errno.lastError());
    try std.testing.expectEqual(Requests{ .drain = true }, consume());
}
