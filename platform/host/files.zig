//! Files under roots the app opens at startup. A root is a directory
//! held open; a file is opened beneath it, and neither a path nor a
//! symbolic link leads out of it. Linux uses `openat2`; macOS opens a
//! link-free relative path from the root descriptor. On a request
//! fiber, opens and reads run on a blocking-work thread.
const std = @import("std");
const builtin = @import("builtin");
const errno = @import("net/errno.zig");
const sync = @import("sync.zig");

pub const RootError = error{ NotFound, NotDirectory, PermissionDenied, Failed };
pub const OpenError = error{ NotFound, Failed };

/// Roots a process may open. A root is held until the process ends.
const maximum_roots = 64;

const Root = struct {
    descriptor: c_int,
};

var roots_lock: sync.Mutex = .{};
var roots: [maximum_roots]Root = undefined;
var root_count = std.atomic.Value(usize).init(0);

/// Opens the directory at `path` as a root; its handle is never 0.
pub fn openRoot(path: []const u8) RootError!u64 {
    var path_buffer: [std.fs.max_path_bytes:0]u8 = undefined;
    if (path.len == 0 or path.len >= path_buffer.len or std.mem.indexOfScalar(u8, path, 0) != null) return error.NotFound;
    @memcpy(path_buffer[0..path.len], path);
    path_buffer[path.len] = 0;
    const descriptor = std.c.open(&path_buffer, .{ .ACCMODE = std.posix.ACCMODE.RDONLY, .DIRECTORY = true, .CLOEXEC = true });
    if (descriptor < 0) return switch (errno.lastError()) {
        std.c.E.NOENT => error.NotFound,
        std.c.E.NOTDIR => error.NotDirectory,
        std.c.E.ACCES, std.c.E.PERM => error.PermissionDenied,
        else => error.Failed,
    };
    errdefer _ = std.c.close(descriptor);
    roots_lock.lock();
    defer roots_lock.unlock();
    const count = root_count.load(std.builtin.AtomicOrder.monotonic);
    if (count == maximum_roots) return error.Failed;
    roots[count] = .{ .descriptor = descriptor };
    root_count.store(count + 1, std.builtin.AtomicOrder.release);
    return count + 1;
}

fn rootOf(handle: u64) ?*const Root {
    const count = root_count.load(std.builtin.AtomicOrder.acquire);
    if (handle == 0 or handle > count) return null;
    return &roots[@intCast(handle - 1)];
}

pub const Entry = struct {
    descriptor: c_int,
    size: u64,
    /// Seconds since the Unix epoch.
    modified_seconds: i64,
    modified_nanoseconds: u32,
    changed_seconds: i64,
    changed_nanoseconds: u32,
    directory: bool,
};

/// Opens `relative`, a path under the root `handle` (empty for the root
/// itself). A path that leads out of the root, an absolute one, one with a
/// NUL byte, and anything but a regular file or a directory are not found.
/// Blocks the thread.
pub fn openBeneath(handle: u64, relative: []const u8) OpenError!Entry {
    const root = rootOf(handle) orelse return error.NotFound;
    var path_buffer: [std.fs.max_path_bytes:0]u8 = undefined;
    const path = if (relative.len == 0) "." else relative;
    if (path.len >= path_buffer.len or path[0] == '/' or std.mem.indexOfScalar(u8, path, 0) != null) return error.NotFound;
    @memcpy(path_buffer[0..path.len], path);
    path_buffer[path.len] = 0;
    const descriptor = try openUnder(root, &path_buffer);
    errdefer _ = std.c.close(descriptor);
    const status = try statusOf(descriptor);
    const directory = std.c.S.ISDIR(status.mode);
    if (!directory and !std.c.S.ISREG(status.mode)) return error.NotFound;
    return .{
        .descriptor = descriptor,
        .size = status.size,
        .modified_seconds = status.modified_seconds,
        .modified_nanoseconds = status.modified_nanoseconds,
        .changed_seconds = status.changed_seconds,
        .changed_nanoseconds = status.changed_nanoseconds,
        .directory = directory,
    };
}

const Status = struct {
    mode: u32,
    size: u64,
    modified_seconds: i64,
    modified_nanoseconds: u32,
    changed_seconds: i64,
    changed_nanoseconds: u32,
};

/// Zig's libc bindings have no `fstat` on Linux; `statx` gives the same.
fn statusOf(descriptor: c_int) OpenError!Status {
    switch (builtin.os.tag) {
        std.Target.Os.Tag.linux => {
            const linux = std.os.linux;
            var buffer: linux.Statx = undefined;
            const result = linux.statx(descriptor, "", linux.AT.EMPTY_PATH, .{ .TYPE = true, .MODE = true, .SIZE = true, .MTIME = true, .CTIME = true }, &buffer);
            if (linux.errno(result) != std.os.linux.E.SUCCESS) return error.Failed;
            return .{
                .mode = buffer.mode,
                .size = buffer.size,
                .modified_seconds = buffer.mtime.sec,
                .modified_nanoseconds = buffer.mtime.nsec,
                .changed_seconds = buffer.ctime.sec,
                .changed_nanoseconds = buffer.ctime.nsec,
            };
        },
        else => {
            var stat: std.c.Stat = undefined;
            if (std.c.fstat(descriptor, &stat) != 0) return error.Failed;
            return .{
                .mode = @intCast(stat.mode),
                .size = @intCast(stat.size),
                .modified_seconds = @intCast(stat.mtime().sec),
                .modified_nanoseconds = @intCast(stat.mtime().nsec),
                .changed_seconds = @intCast(stat.ctime().sec),
                .changed_nanoseconds = @intCast(stat.ctime().nsec),
            };
        },
    }
}

/// Non-blocking, so a FIFO placed under the root does not hold the thread.
const open_flags: std.c.O = .{ .ACCMODE = std.posix.ACCMODE.RDONLY, .CLOEXEC = true, .NONBLOCK = true };

fn openUnder(root: *const Root, path: [*:0]const u8) OpenError!c_int {
    return switch (builtin.os.tag) {
        std.Target.Os.Tag.linux => openBeneathLinux(root.descriptor, path),
        std.Target.Os.Tag.macos => openBeneathMac(root, path),
        else => @compileError("files are served on Linux and macOS"),
    };
}

const OpenHow = extern struct {
    flags: u64,
    mode: u64,
    resolve: u64,
};
const resolve_beneath: u64 = 0x08;
const resolve_no_magiclinks: u64 = 0x02;

fn openBeneathLinux(root: c_int, path: [*:0]const u8) OpenError!c_int {
    const linux = std.os.linux;
    var how = OpenHow{
        .flags = @as(u32, @bitCast(open_flags)),
        .mode = 0,
        .resolve = resolve_beneath | resolve_no_magiclinks,
    };
    while (true) {
        const result = linux.syscall4(linux.SYS.openat2, @bitCast(@as(isize, root)), @intFromPtr(path), @intFromPtr(&how), @sizeOf(OpenHow));
        switch (linux.errno(result)) {
            std.os.linux.E.SUCCESS => return @intCast(result),
            std.os.linux.E.INTR => continue,
            // Out of the root (`EXDEV`), missing, or not allowed: all are
            // simply not there for the client.
            std.os.linux.E.XDEV, std.os.linux.E.NOENT, std.os.linux.E.NOTDIR, std.os.linux.E.LOOP, std.os.linux.E.ACCES, std.os.linux.E.PERM, std.os.linux.E.NAMETOOLONG => return error.NotFound,
            else => return error.Failed,
        }
    }
}

fn openBeneathMac(root: *const Root, path: [*:0]const u8) OpenError!c_int {
    // Darwin's O_NOFOLLOW_ANY applies to every component. The pinned Zig
    // binding names this bit ALERT.
    const nofollow_any: u32 = 0x20000000;
    const confined_flags: std.c.O = @bitCast(@as(u32, @bitCast(open_flags)) | nofollow_any);
    if (!hasParentComponent(std.mem.span(path))) {
        if (try macOpenAt(root.descriptor, path, confined_flags)) |descriptor| return descriptor;
    }

    // Resolve links to a candidate name. Root and file names can change
    // between F_GETPATH calls, so only the descriptor-relative reopen can
    // authorize serving it.
    var lookup_flags = open_flags;
    lookup_flags.EVTONLY = true;
    const candidate = try macOpenAt(root.descriptor, path, lookup_flags) orelse return error.NotFound;
    defer close(candidate);
    var root_buffer: [std.fs.max_path_bytes]u8 = undefined;
    var file_buffer: [std.fs.max_path_bytes]u8 = undefined;
    const root_path = try realPathOf(root.descriptor, &root_buffer);
    const file_path = try realPathOf(candidate, &file_buffer);
    const relative = relativeToRoot(root_path, file_path) orelse return error.NotFound;
    const descriptor = try macOpenAt(root.descriptor, relative.ptr, confined_flags) orelse return error.NotFound;
    errdefer close(descriptor);
    var expected: std.c.Stat = undefined;
    var actual: std.c.Stat = undefined;
    if (std.c.fstat(candidate, &expected) != 0 or std.c.fstat(descriptor, &actual) != 0) return error.Failed;
    if (actual.dev != expected.dev or actual.ino != expected.ino) return error.NotFound;
    return descriptor;
}

/// A symlink refused by the flags or a link loop returns null.
fn macOpenAt(root: c_int, path: [*:0]const u8, flags: std.c.O) OpenError!?c_int {
    while (true) {
        const descriptor = std.c.openat(root, path, flags);
        if (descriptor >= 0) return descriptor;
        switch (errno.lastError()) {
            std.c.E.INTR => continue,
            std.c.E.LOOP => return null,
            std.c.E.NOENT, std.c.E.NOTDIR, std.c.E.ACCES, std.c.E.PERM, std.c.E.NAMETOOLONG => return error.NotFound,
            else => return error.Failed,
        }
    }
}

fn realPathOf(descriptor: c_int, buffer: *[std.fs.max_path_bytes]u8) error{Failed}![:0]const u8 {
    if (std.c.fcntl(descriptor, std.c.F.GETPATH, buffer) != 0) return error.Failed;
    const end = std.mem.indexOfScalar(u8, buffer, 0) orelse return error.Failed;
    return buffer[0..end :0];
}

fn hasParentComponent(path: []const u8) bool {
    var components = std.mem.splitScalar(u8, path, '/');
    while (components.next()) |component| {
        if (std.mem.eql(u8, component, "..")) return true;
    }
    return false;
}

fn relativeToRoot(root: []const u8, path: [:0]const u8) ?[:0]const u8 {
    if (root.len == 0 or !std.mem.startsWith(u8, path, root)) return null;
    if (path.len == root.len) return ".";
    const boundary = if (std.mem.eql(u8, root, "/")) 0 else root.len;
    if (path[boundary] != '/') return null;
    const suffix = path[boundary + 1 ..];
    if (suffix.len == 0 or suffix[0] == '/' or hasParentComponent(suffix)) return null;
    return suffix;
}

/// Reads up to `buffer.len` bytes at `offset`; 0 at the end. Blocks the
/// thread.
pub fn readAt(descriptor: c_int, buffer: []u8, offset: u64) error{Failed}!usize {
    while (true) {
        const count = std.c.pread(descriptor, buffer.ptr, buffer.len, @intCast(offset));
        if (count >= 0) return @intCast(count);
        if (errno.lastError() == std.c.E.INTR) continue;
        return error.Failed;
    }
}

pub fn close(descriptor: c_int) void {
    _ = std.c.close(descriptor);
}

test "a canonical file name yields a confined relative path" {
    try std.testing.expectEqualStrings(".", relativeToRoot("/srv/public", "/srv/public").?);
    try std.testing.expectEqualStrings("a.txt", relativeToRoot("/srv/public", "/srv/public/a.txt").?);
    try std.testing.expectEqualStrings("srv/public", relativeToRoot("/", "/srv/public").?);
    try std.testing.expect(relativeToRoot("/srv/public", "/srv/publicity/a.txt") == null);
    try std.testing.expect(relativeToRoot("/srv/public", "/srv/public//a.txt") == null);
    try std.testing.expect(relativeToRoot("/srv/public", "/srv/public/sub/../a.txt") == null);
}
