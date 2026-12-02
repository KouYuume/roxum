//! A request's ID: decided by the host when the request head arrives,
//! passed to Roc as `Http.Request.request_id`, and written in the host's logs,
//! so even a request the host answers without running the app has one.
const std = @import("std");
const http1_types = @import("http1/types.zig");
const random = @import("effect/random.zig");
const sync = @import("sync.zig");

/// Where the ID comes from, as `Server.RequestIdSource` says.
pub const Source = enum {
    /// A new random 128-bit ID for every request.
    generate,
    /// The request's single valid `x-request-id`, or a new one without it.
    trust_incoming,
};

/// An incoming ID is 1 to 128 visible ASCII bytes, as `RequestId` in
/// roxum-trace checked before the host decided IDs.
pub const maximum_bytes: usize = 128;
const generated_bytes: usize = 32;

pub const Id = struct {
    bytes: [maximum_bytes]u8 = undefined,
    len: u8 = 0,

    pub fn slice(self: *const Id) []const u8 {
        return self.bytes[0..self.len];
    }
};

pub fn decide(source: Source, headers: []const http1_types.Header, head_bytes: []const u8) Id {
    switch (source) {
        Source.generate => {},
        Source.trust_incoming => if (incoming(headers, head_bytes)) |value| return copied(value),
    }
    var bytes: [16]u8 = undefined;
    pool.take(&bytes);
    return generated(
        std.mem.readInt(u64, bytes[0..8], std.builtin.Endian.little),
        std.mem.readInt(u64, bytes[8..16], std.builtin.Endian.little),
    );
}

/// Kernel random bytes for generated IDs, read 256 at a time: an ID is made
/// for every request, and one system call each was a measurable part of a
/// small request. Every byte is used for one ID only. A forked child starts
/// with an empty pool, so it never repeats its parent's IDs. Values an app
/// asks for (`Random`) do not come from here.
const Pool = struct {
    mutex: sync.Lock = .{},
    bytes: [256]u8 = undefined,
    used: usize = 256,
    fork_hook_registered: bool = false,

    fn take(self: *Pool, out: *[16]u8) void {
        self.mutex.lock();
        defer self.mutex.unlock();
        if (self.used == self.bytes.len) {
            if (!self.fork_hook_registered) {
                // Without the hook a child could repeat IDs, so fall back to
                // one read per ID.
                if (pthread_atfork(null, null, emptyInChild) != 0) return random.fill(out);
                self.fork_hook_registered = true;
            }
            random.fill(&self.bytes);
            self.used = 0;
        }
        out.* = self.bytes[self.used..][0..16].*;
        self.used += 16;
    }

    /// The parent's other threads do not exist in the child, so a lock one
    /// of them held would never be released.
    fn emptyInChild() callconv(std.builtin.CallingConvention.c) void {
        pool.mutex = .{};
        pool.used = pool.bytes.len;
    }
};

var pool: Pool = .{};

extern "c" fn pthread_atfork(prepare: ?*const fn () callconv(std.builtin.CallingConvention.c) void, parent: ?*const fn () callconv(std.builtin.CallingConvention.c) void, child: ?*const fn () callconv(std.builtin.CallingConvention.c) void) c_int;

/// HTTP/2 fields have owned slices instead of HTTP/1 parser offsets.
pub fn decideFields(source: Source, fields: []const @import("http_field.zig").Header) Id {
    if (source == Source.trust_incoming) {
        var found: ?[]const u8 = null;
        var repeated = false;
        for (fields) |field| {
            if (!std.ascii.eqlIgnoreCase(field.name, "x-request-id")) continue;
            if (found != null) repeated = true;
            found = field.value;
        }
        if (!repeated) {
            if (found) |value| {
                if (value.len > 0 and value.len <= maximum_bytes) {
                    var valid = true;
                    for (value) |byte| if (byte < 0x21 or byte > 0x7e) {
                        valid = false;
                    };
                    if (valid) return copied(value);
                }
            }
        }
    }
    return decide(Source.generate, &.{}, "");
}

/// The value of the single `x-request-id` field when it is a valid ID.
/// Repeated fields cannot name one request, so they count as none.
fn incoming(headers: []const http1_types.Header, head_bytes: []const u8) ?[]const u8 {
    var found: ?[]const u8 = null;
    for (headers) |header| {
        if (!std.ascii.eqlIgnoreCase(header.name.slice(head_bytes), "x-request-id")) continue;
        if (found != null) return null;
        found = header.value.slice(head_bytes);
    }
    const value = found orelse return null;
    if (value.len == 0 or value.len > maximum_bytes) return null;
    for (value) |byte| if (byte < 0x21 or byte > 0x7e) return null;
    return value;
}

fn copied(value: []const u8) Id {
    var id = Id{ .len = @intCast(value.len) };
    @memcpy(id.bytes[0..value.len], value);
    return id;
}

/// Two random words as 32 lowercase hex digits, the form of a W3C Trace
/// Context trace ID.
fn generated(high: u64, low: u64) Id {
    var id = Id{ .len = generated_bytes };
    var words: [16]u8 = undefined;
    std.mem.writeInt(u64, words[0..8], high, std.builtin.Endian.big);
    std.mem.writeInt(u64, words[8..16], low, std.builtin.Endian.big);
    id.bytes[0..generated_bytes].* = std.fmt.bytesToHex(words, std.fmt.Case.lower);
    return id;
}

const testing = std.testing;

/// A head holding `x-request-id` fields with the given values, and the
/// parsed spans that point into it.
const TestHead = struct {
    bytes: [1024]u8 = undefined,
    headers: [4]http1_types.Header = undefined,
    count: usize = 0,
    length: usize = 0,

    fn add(self: *TestHead, name: []const u8, value: []const u8) void {
        const name_start = self.length;
        @memcpy(self.bytes[name_start..][0..name.len], name);
        const value_start = name_start + name.len;
        @memcpy(self.bytes[value_start..][0..value.len], value);
        self.length = value_start + value.len;
        self.headers[self.count] = .{
            .name = .{ .start = @intCast(name_start), .len = @intCast(name.len) },
            .value = .{ .start = @intCast(value_start), .len = @intCast(value.len) },
        };
        self.count += 1;
    }

    fn decideWith(self: *const TestHead, source: Source) Id {
        return decide(source, self.headers[0..self.count], self.bytes[0..self.length]);
    }
};

fn expectGenerated(id: Id) !void {
    try testing.expectEqual(generated_bytes, id.slice().len);
    for (id.slice()) |byte| try testing.expect(std.ascii.isDigit(byte) or (byte >= 'a' and byte <= 'f'));
}

fn expectTrusted(value: []const u8) !void {
    var head = TestHead{};
    head.add("x-request-id", value);
    try testing.expectEqualStrings(value, head.decideWith(Source.trust_incoming).slice());
}

fn expectIgnored(value: []const u8) !void {
    var head = TestHead{};
    head.add("x-request-id", value);
    try expectGenerated(head.decideWith(Source.trust_incoming));
}

test "a generated ID is the two words in lowercase hex, zero-padded" {
    try testing.expectEqualStrings("00000000000000000000000000000000", generated(0, 0).slice());
    try testing.expectEqualStrings("0000000000000001fffffffffffffffe", generated(1, std.math.maxInt(u64) - 1).slice());
    try testing.expectEqualStrings("ffffffffffffffffffffffffffffffff", generated(std.math.maxInt(u64), std.math.maxInt(u64)).slice());
}

test "generate ignores a valid incoming ID and makes a new one each time" {
    var head = TestHead{};
    head.add("x-request-id", "from-the-client");
    const first = head.decideWith(Source.generate);
    const second = head.decideWith(Source.generate);
    try expectGenerated(first);
    try expectGenerated(second);
    try testing.expect(!std.mem.eql(u8, first.slice(), second.slice()));
}

test "generated IDs stay distinct across a refill of the random pool" {
    // 256 bytes hold 16 IDs: 15, 16 and 17 IDs end before, at, and after the
    // refill, whatever the pool held when the test started.
    var seen: [33][generated_bytes]u8 = undefined;
    for (&seen, 0..) |*slot, count| {
        const id = decide(Source.generate, &.{}, "");
        try expectGenerated(id);
        slot.* = id.bytes[0..generated_bytes].*;
        for (seen[0..count]) |earlier| try testing.expect(!std.mem.eql(u8, &earlier, slot));
    }
}

test "a forked child starts with an empty random pool" {
    _ = decide(Source.generate, &.{}, "");
    try testing.expect(pool.fork_hook_registered);
    const used = pool.used;
    Pool.emptyInChild();
    try testing.expectEqual(pool.bytes.len, pool.used);
    pool.used = used;
}

test "an incoming ID of 1 to 128 bytes is kept; 0 and 129 are replaced" {
    try expectIgnored("");
    try expectTrusted("a");
    try expectTrusted(&@as([128]u8, @splat('a')));
    try expectIgnored(&@as([129]u8, @splat('a')));
}

test "an incoming ID of visible ASCII is kept; space, DEL, and non-ASCII are replaced" {
    try expectIgnored(" ");
    try expectTrusted("!");
    try expectTrusted("~");
    try expectIgnored("\x7f");
    try expectIgnored("\xc3\xa9");
}

test "only a single x-request-id field is kept, whatever the case of its name" {
    var none = TestHead{};
    none.add("x-other", "a");
    try expectGenerated(none.decideWith(Source.trust_incoming));

    var one = TestHead{};
    one.add("X-Request-ID", "a");
    try testing.expectEqualStrings("a", one.decideWith(Source.trust_incoming).slice());

    var two = TestHead{};
    two.add("x-request-id", "a");
    two.add("x-request-id", "a");
    try expectGenerated(two.decideWith(Source.trust_incoming));
}

test "hex encoding preserves word order and nibble boundaries" {
    try testing.expectEqualStrings("0123456789abcdeffedcba9876543210", generated(0x0123456789abcdef, 0xfedcba9876543210).slice());
    // Nearest integer values around the one-to-two-hex-digit boundary.
    for ([_]u64{ 15, 16, 17 }) |word| {
        var expected: [32]u8 = undefined;
        _ = try std.fmt.bufPrint(&expected, "{x:0>16}{x:0>16}", .{ word, word });
        try testing.expectEqualStrings(&expected, generated(word, word).slice());
    }
}

test "owned field request IDs preserve valid boundaries and reject duplicates or invalid bytes" {
    const Header = @import("http_field.zig").Header;
    for ([_]usize{ 1, 2, 127, 128 }) |length| {
        const bytes: [128]u8 = @splat('a');
        const id = decideFields(Source.trust_incoming, &.{Header{ .name = "x-request-id", .value = bytes[0..length] }});
        try std.testing.expectEqualStrings(bytes[0..length], id.slice());
    }
    for ([_][]const u8{ "!", "~" }) |value| {
        const id = decideFields(Source.trust_incoming, &.{Header{ .name = "x-request-id", .value = value }});
        try std.testing.expectEqualStrings(value, id.slice());
    }
    for ([_][]const u8{ "", &@as([129]u8, @splat('a')), " ", "\x7f" }) |value| {
        const id = decideFields(Source.trust_incoming, &.{Header{ .name = "x-request-id", .value = value }});
        try std.testing.expectEqual(@as(u8, 32), id.len);
    }
    const repeated = decideFields(Source.trust_incoming, &.{ Header{ .name = "x-request-id", .value = "same" }, Header{ .name = "x-request-id", .value = "same" } });
    try std.testing.expectEqual(@as(u8, 32), repeated.len);
}
