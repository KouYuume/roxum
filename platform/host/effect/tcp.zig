//! `Tcp`: outbound connections in pools the host keeps (D13). The Roc Model
//! cannot change between requests, so connections that outlive a request
//! have to be the host's. Every wait goes through `tcp.waitFor`, so on a
//! request fiber only the request waits. Roc borrows a connection
//! only inside `Tcp.with!` or `Tcp.with_origin!`, which always return it.
//!
//! Two kinds of pool: the ones `Tcp.pool!` makes in `init!` for one known
//! server each, and origin pools, which `Tcp.with_origin!` makes when an
//! origin (host, port, CA) is first used, for an HTTP client whose servers
//! are known only at run time. Origin pools share the limits below
//! and are dropped once they have no connections.
//!
//! Every thread of the process shares the pools. `state_lock` guards
//! the pool and lease tables and each connection's `state`, `handle`, `holder`, and
//! `idle_since`, and each pool's `waiters`; it is never held while waiting.
//! The rest of a lent connection (socket, TLS session, scopes) belongs to
//! the request that holds it. An origin pool is empty only while the lock
//! is held, so dropping an unused one never takes a pool from under a
//! request about to use it.
const std = @import("std");
const sync = @import("../sync.zig");
const abi = @import("../roc_platform_abi.zig");
const allocator_context = @import("../allocator/context.zig");
const fiber = @import("../fiber.zig");
const fiber_wait = @import("../fiber_wait.zig");
const request_bridge = @import("../bridge/request.zig");
const resolver = @import("../resolver.zig");
const runtime = @import("../runtime.zig");
const secret = @import("secret.zig");
const tcp = @import("../net/tcp.zig");
const tls = @import("../tls.zig");
const request_memory = @import("../allocator/request_memory.zig");
const metrics = @import("../metrics.zig");

const maximum_pools = 32;
const maximum_connections_per_pool = 1024;
/// Origin pools: connections in use at once per origin, idle connections
/// across all origins, and how long one may stay idle.
const default_connections_per_origin = 64;
const default_idle_origin_connections = 100;
const default_origin_idle_milliseconds = 90_000;
/// `Tcp.configure_origins!` can change these during `init!` until the first origin pool.
var origin_limits = OriginLimits{};
/// Startup or earlier pool creation freezes the limits under state_lock.
var origin_limits_frozen = false;
/// The process's threads, which `Auto` origin limits scale with.
var thread_count: usize = 1;
var state_lock: sync.Mutex = .{};

/// Null is `Server.Count.Auto`: the default for each thread.
const OriginLimits = struct {
    connections_per_origin: ?usize = null,
    idle_connections: ?usize = null,
    idle_nanoseconds: u64 = default_origin_idle_milliseconds * std.time.ns_per_ms,
};
/// Upper bound on origin pools; their indices follow the fixed pools.
const maximum_origins = 0xffff - maximum_pools;
/// The most bytes one read returns.
pub const maximum_read_bytes = 64 * 1024;

const State = enum { empty, idle, lent };

const Connection = struct {
    state: State = .empty,
    socket: tcp.Socket = -1,
    session: ?*tls.Session = null,
    /// Nonzero while this connection has an entry in the active lease table.
    handle: u64 = 0,
    /// When an origin pool's connection last went idle.
    idle_since: u64 = 0,
    /// Opened for the current lease: the client must start its protocol.
    new: bool = false,
    /// The request fiber the connection is lent to, so a request that
    /// crashes gives it back. Null in `init!`.
    holder: ?*fiber.Fiber = null,
    /// When it was lent, for the metrics.
    lent_at: u64 = 0,
    /// Not to be returned to the pool: a read or write failed, or the
    /// client called `discard!`.
    broken: bool = false,
    next_scope: u64 = 0,
    scopes: std.ArrayList(u64) = .empty,

    fn clearScopes(self: *Connection) void {
        self.scopes.deinit(std.heap.smp_allocator);
        self.scopes = std.ArrayList(u64).empty;
    }

    fn openScope(self: *Connection) u64 {
        if (self.next_scope == std.math.maxInt(u64)) return 0;
        self.next_scope += 1;
        self.scopes.append(std.heap.smp_allocator, self.next_scope) catch return 0;
        return self.next_scope;
    }

    fn closeScope(self: *Connection, id: u64) void {
        for (self.scopes.items, 0..) |scope, index| {
            if (scope == id) {
                self.scopes.shrinkRetainingCapacity(index);
                return;
            }
        }
    }

    fn endLease(self: *Connection) void {
        if (self.handle == 0) return;
        const removed = leases.remove(self.handle);
        std.debug.assert(removed);
        self.handle = 0;
    }

    fn close(self: *Connection) void {
        self.endLease();
        self.clearScopes();
        if (self.session) |session| session.destroy();
        if (self.socket != -1) tcp.closeSocket(self.socket);
        self.socket = -1;
        self.session = null;
        self.state = .empty;
        self.new = false;
        self.broken = false;
        self.holder = null;
        self.lent_at = 0;
    }
};

/// A request fiber waiting for a connection, and the wait it waits in. A
/// wake may come from another thread than the fiber's.
const Waiter = struct {
    target: *fiber.Fiber,
    serial: u64,
};

const Pool = struct {
    host: []u8,
    port: u16,
    /// Made by `with_origin!` rather than `pool!`.
    origin: bool = false,
    bundle: ?*std.crypto.Certificate.Bundle,
    /// TLS waits for the client to call `start_tls`.
    tls_later: bool,
    connect_timeout_milliseconds: u64,
    acquire_timeout_milliseconds: u64,
    connections: []Connection,
    /// Request fibers waiting for a connection, first come first served.
    waiters: std.ArrayList(Waiter) = .empty,
    /// Entries before this index have already been woken. Protected by state_lock.
    next_waiter: usize = 0,
    /// The pool's origin in the metrics, found when it first lends.
    metrics_origin: ?usize = null,

    /// The pool's origin index in the metrics, `host:port`.
    fn metricsOrigin(self: *Pool) usize {
        if (self.metrics_origin) |index| return index;
        var buffer: [272]u8 = undefined;
        const name = std.fmt.bufPrint(&buffer, "{s}:{d}", .{ self.host, self.port }) catch self.host;
        const index = metrics.originIndex(name);
        self.metrics_origin = index;
        return index;
    }

    /// Notes that `connection` is lent now, after a wait since `asked_at`.
    fn noteLent(self: *Pool, connection: *Connection, asked_at: u64) void {
        if (!metrics.enabled()) return;
        const now = tcp.monotonicNanoseconds() catch return;
        connection.lent_at = now;
        metrics.observeOriginWait(self.metricsOrigin(), now -| asked_at);
    }

    /// Notes that `connection` came back or was closed while lent.
    fn noteReturned(self: *Pool, connection: *const Connection) void {
        if (!metrics.enabled() or connection.lent_at == 0) return;
        const now = tcp.monotonicNanoseconds() catch return;
        metrics.observeOriginHold(self.metricsOrigin(), now -| connection.lent_at);
    }

    /// Resumes the first waiting fiber not already woken, if any, at once:
    /// a connection is free or a slot is empty. The fiber stays in
    /// `waiters` until it runs, which keeps an origin pool from being
    /// dropped under it.
    fn wakeOne(self: *Pool) void {
        if (self.next_waiter == self.waiters.items.len) return;
        const waiter = self.waiters.items[self.next_waiter];
        self.next_waiter += 1;
        fiber_wait.wake(waiter.target, waiter.serial);
    }

    /// A release during the heartbeat already selected its waiter. Only
    /// unselected waiters need a new serial, in their original FIFO position.
    fn renewWaiter(self: *Pool, target: *fiber.Fiber) bool {
        for (self.waiters.items[self.next_waiter..]) |*waiter| {
            if (waiter.target != target) continue;
            waiter.serial = target.wait_serial + 1;
            return true;
        }
        return false;
    }

    /// Returns whether the pool had selected this waiter for a released slot.
    fn removeWaiter(self: *Pool, target: *fiber.Fiber) bool {
        for (self.waiters.items, 0..) |item, index| {
            if (item.target == target) {
                _ = self.waiters.orderedRemove(index);
                const selected = index < self.next_waiter;
                if (selected) self.next_waiter -= 1;
                return selected;
            }
        }
        return false;
    }
};

var pools: [maximum_pools]?*Pool = @splat(null);
var origins: std.ArrayList(?*Pool) = .empty;
var leases = std.AutoHashMap(u64, Lease).init(std.heap.smp_allocator);
var last_handle: u64 = 0;

/// Called under state_lock. Publish the lease only after its table entry fits.
fn beginLease(pool: *Pool, pool_index: usize, connection: *Connection) error{Busy}!u64 {
    // The available slot still needs a waiter if registration fails.
    errdefer pool.wakeOne();
    if (last_handle == std.math.maxInt(u64)) return error.Busy;
    const handle = last_handle + 1;
    leases.put(handle, .{ .pool = pool, .pool_index = pool_index, .connection = connection }) catch return error.Busy;
    last_handle = handle;
    connection.handle = handle;
    connection.state = State.lent;
    connection.holder = fiber.current();
    return handle;
}

fn poolAt(pool_index: usize) ?*Pool {
    if (pool_index < maximum_pools) return pools[pool_index];
    const origin_index = pool_index - maximum_pools;
    if (origin_index >= origins.items.len) return null;
    return origins.items[origin_index];
}

const Lease = struct { pool: *Pool, pool_index: usize, connection: *Connection };

fn leaseOf(handle: u64) ?Lease {
    state_lock.lock();
    defer state_lock.unlock();
    return leases.get(handle);
}

fn rocHost() abi.RocHost {
    const context = allocator_context.current() orelse @panic("allocator context is not set");
    return runtime.makeRocHost(@ptrCast(context.host_allocator));
}

pub fn hostedTcpPool(options: abi.HostTcpPoolArgs) callconv(std.builtin.CallingConvention.c) abi.HostTcpMade {
    var roc_host = rocHost();
    defer options.decref(&roc_host);
    const host = options.host.asSlice();
    if (host.len == 0 or host.len >= 256 or options.port == 0 or options.tls > 2 or
        options.maximum_connections == 0 or options.maximum_connections > maximum_connections_per_pool)
    {
        return made(.Invalid, 0);
    }
    const bundle = switch (options.tls) {
        0 => null,
        1 => tls.bundleFor(null) catch return made(.CaUnavailable, 0),
        else => tls.bundleFor(options.ca_file.asSlice()) catch return made(.CaUnavailable, 0),
    };
    state_lock.lock();
    defer state_lock.unlock();
    const index = for (pools, 0..) |item, index| {
        if (item == null) break index;
    } else return made(.TooMany, 0);

    const count: usize = @intCast(options.maximum_connections);
    const pool = std.heap.smp_allocator.create(Pool) catch return made(.Invalid, 0);
    const connections = std.heap.smp_allocator.alloc(Connection, count) catch {
        std.heap.smp_allocator.destroy(pool);
        return made(.Invalid, 0);
    };
    @memset(connections, .{});
    const stored_host = std.heap.smp_allocator.dupe(u8, host) catch {
        std.heap.smp_allocator.free(connections);
        std.heap.smp_allocator.destroy(pool);
        return made(.Invalid, 0);
    };
    pool.* = .{
        .host = stored_host,
        .port = options.port,
        .bundle = bundle,
        .tls_later = options.tls_later and bundle != null,
        .connect_timeout_milliseconds = options.connect_timeout_milliseconds,
        .acquire_timeout_milliseconds = options.acquire_timeout_milliseconds,
        .connections = connections,
    };
    pools[index] = pool;
    return made(.Made, index + 1);
}

fn made(tag: abi.HostTcpMadeTag, handle: u64) abi.HostTcpMade {
    var result: abi.HostTcpMade = undefined;
    result.payload = std.mem.zeroes(@TypeOf(result.payload));
    result.tag = tag;
    if (tag == .Made) {
        const payload: *u64 = @ptrCast(@alignCast(&result.payload));
        payload.* = handle;
    }
    return result;
}

fn acquired(tag: abi.HostTcpAcquiredTag, handle: u64) abi.HostTcpAcquired {
    var result: abi.HostTcpAcquired = undefined;
    result.payload = std.mem.zeroes(@TypeOf(result.payload));
    result.tag = tag;
    if (tag == .Lent) {
        const payload: *u64 = @ptrCast(@alignCast(&result.payload));
        payload.* = handle;
    }
    return result;
}

const OpenError = error{ ResolveFailed, ResolveTimedOut, ConnectFailed, ConnectTimedOut, TlsFailed };

/// Connects to the first of the host's addresses that accepts, then runs
/// the TLS handshake when the pool asks for it.
fn open(pool: *Pool, connection: *Connection, deadline: tcp.Deadline) OpenError!void {
    const addresses = resolver.resolve(pool.host, pool.port, deadline) catch |err| return switch (err) {
        error.ResolveTimeout => error.ResolveTimedOut,
        else => error.ResolveFailed,
    };
    var last: OpenError = error.ConnectFailed;
    const socket = for (addresses.slice()) |*address| {
        break tcp.connectUntil(address.sockaddr(), address.length, deadline) catch |err| {
            last = if (err == error.ConnectTimeout) error.ConnectTimedOut else error.ConnectFailed;
            if (err == error.ConnectTimeout) return last;
            continue;
        };
    } else return last;
    connection.socket = socket;
    if (pool.tls_later) return;
    if (pool.bundle) |bundle| {
        // `lend` closes the socket under the lock.
        connection.session = tls.Session.connect(socket, pool.host, bundle, deadline) catch |err| {
            return switch (err) {
                error.Timeout => error.ConnectTimedOut,
                else => error.TlsFailed,
            };
        };
    }
}

/// Stops the request at this effect when its client went, or the worker
/// drains, while it waited writing its body, once the effect
/// has cleaned up.
pub fn hostedTcpAcquire(pool_handle: u64) callconv(std.builtin.CallingConvention.c) abi.HostTcpAcquired {
    const result = hostedTcpAcquireInner(pool_handle);
    fiber_wait.stopIfStreamEnds();
    return result;
}

fn hostedTcpAcquireInner(pool_handle: u64) abi.HostTcpAcquired {
    if (pool_handle == 0 or pool_handle > maximum_pools) return acquired(.Busy, 0);
    const pool_index: usize = @intCast(pool_handle - 1);
    state_lock.lock();
    const pool = pools[pool_index] orelse {
        state_lock.unlock();
        return acquired(.Busy, 0);
    };
    const deadline = tcp.Deadline.afterMilliseconds(pool.acquire_timeout_milliseconds) catch {
        state_lock.unlock();
        return acquired(.Busy, 0);
    };
    return lend(pool, pool_index, deadline, null, true);
}

/// Lends an idle connection of `pool`, or opens one in an empty slot, or
/// waits for one until `deadline`. A new connection must connect by
/// `connect_deadline` when given, else by the pool's connect timeout.
/// Called with `state_lock` held; returns with it released.
fn lend(pool: *Pool, pool_index: usize, deadline: tcp.Deadline, connect_deadline: ?tcp.Deadline, reuse_idle: bool) abi.HostTcpAcquired {
    const asked_at = if (metrics.enabled()) tcp.monotonicNanoseconds() catch 0 else 0;
    while (true) {
        // An idle connection the server has not closed meanwhile.
        for (pool.connections) |*connection| {
            if (!reuse_idle) break;
            if (connection.state != .idle) continue;
            if (!tcp.isQuiet(connection.socket)) {
                connection.close();
                continue;
            }
            const handle = beginLease(pool, pool_index, connection) catch {
                state_lock.unlock();
                return acquired(abi.HostTcpAcquiredTag.Busy, 0);
            };
            connection.new = false;
            pool.noteLent(connection, asked_at);
            state_lock.unlock();
            return acquired(abi.HostTcpAcquiredTag.Lent, handle);
        }
        // Room for a new one. The slot is taken before connecting, which may
        // suspend this request while others run. Without `reuse_idle`, an
        // idle connection gives up its slot when no slot is empty.
        const empty_slot = for (pool.connections) |connection| {
            if (connection.state == .empty) break true;
        } else false;
        if (!reuse_idle and !empty_slot) {
            for (pool.connections) |*connection| {
                if (connection.state == .idle) {
                    connection.close();
                    break;
                }
            }
        }
        for (pool.connections) |*connection| {
            if (connection.state != .empty) continue;
            const handle = beginLease(pool, pool_index, connection) catch {
                state_lock.unlock();
                return acquired(abi.HostTcpAcquiredTag.Busy, 0);
            };
            state_lock.unlock();
            const opened: OpenError!void = if (connect_deadline) |given| open(pool, connection, given) else blk: {
                const own = tcp.Deadline.afterMilliseconds(pool.connect_timeout_milliseconds) catch break :blk error.ConnectFailed;
                break :blk open(pool, connection, own);
            };
            opened catch |err| {
                state_lock.lock();
                connection.close();
                pool.wakeOne();
                state_lock.unlock();
                return acquired(switch (err) {
                    error.ResolveFailed => .ResolveFailed,
                    error.ResolveTimedOut => .ResolveTimedOut,
                    error.ConnectFailed => .ConnectFailed,
                    error.ConnectTimedOut => .ConnectTimedOut,
                    error.TlsFailed => .TlsFailed,
                }, 0);
            };
            connection.new = true;
            state_lock.lock();
            pool.noteLent(connection, asked_at);
            state_lock.unlock();
            return acquired(abi.HostTcpAcquiredTag.Lent, handle);
        }
        // Every connection is in use: wait for one to come back. Off a
        // request fiber (in `init!`) nothing else could return one.
        const busy = busy: {
            const self = fiber.current() orelse break :busy true;
            if (tcp.fiber_wait == null) break :busy true;
            const now = tcp.monotonicNanoseconds() catch break :busy true;
            if (deadline.hasPassedAt(now)) break :busy true;
            // `waitOnce` numbers the wait it starts next.
            pool.waiters.append(std.heap.smp_allocator, .{ .target = self, .serial = self.wait_serial + 1 }) catch break :busy true;
            while (true) {
                state_lock.unlock();
                const outcome = fiber_wait.waitOnce(self, -1, 0, deadline.expires_at_nanoseconds);
                state_lock.lock();
                if (outcome != null or !pool.renewWaiter(self)) break;
            }
            const selected = pool.removeWaiter(self);
            if (self.stop.load(std.builtin.AtomicOrder.acquire) != fiber.Stop.none) {
                if (selected) pool.wakeOne();
                break :busy true;
            }
            break :busy false;
        };
        if (busy) {
            state_lock.unlock();
            return acquired(.Busy, 0);
        }
    }
}

/// Loads the CA certificates for an origin client in `init!`.
pub fn hostedTcpCheckCa(tls_code: u8, ca_file: abi.RocStr) callconv(std.builtin.CallingConvention.c) bool {
    var roc_host = rocHost();
    defer ca_file.decref(&roc_host);
    _ = bundleOf(tls_code, ca_file.asSlice()) catch return false;
    return true;
}

fn bundleOf(tls_code: u8, ca_file: []const u8) error{CaUnavailable}!?*std.crypto.Certificate.Bundle {
    return switch (tls_code) {
        0 => null,
        1 => tls.bundleFor(null) catch error.CaUnavailable,
        2 => tls.bundleFor(ca_file) catch error.CaUnavailable,
        else => error.CaUnavailable,
    };
}

/// The thread count is unknown during `init!`, so `setThreads` checks
/// the upper bounds on fixed counts when the application returns it.
pub fn hostedTcpConfigureOrigins(options: abi.HostTcpConfigure_originsArgs) callconv(std.builtin.CallingConvention.c) bool {
    state_lock.lock();
    defer state_lock.unlock();
    if (origin_limits_frozen) return false;
    if (!options.connections_auto and options.connections_per_origin == 0) return false;
    if (options.idle_timeout_milliseconds == 0 or options.idle_timeout_milliseconds > 3_600_000) return false;
    const connections = if (options.connections_auto) null else std.math.cast(usize, options.connections_per_origin) orelse return false;
    const idle = if (options.idle_auto) null else std.math.cast(usize, options.idle_connections) orelse return false;
    origin_limits = .{
        .connections_per_origin = connections,
        .idle_connections = idle,
        .idle_nanoseconds = options.idle_timeout_milliseconds * std.time.ns_per_ms,
    };
    return true;
}

/// Freeze the validated limits before handlers run, even if `init!`
/// never opened an origin pool.
pub fn setThreads(threads: usize) error{ OriginLimitsTooLarge, OutOfMemory }!void {
    return setThreadsAt(threads, tcp.monotonicNanoseconds() catch null);
}

fn setThreadsAt(threads: usize, now: ?u64) error{ OriginLimitsTooLarge, OutOfMemory }!void {
    state_lock.lock();
    defer state_lock.unlock();
    if ((origin_limits.connections_per_origin orelse 0) > maximum_connections_per_pool * threads) return error.OriginLimitsTooLarge;
    if ((origin_limits.idle_connections orelse 0) > 65_536 * threads) return error.OriginLimitsTooLarge;

    // Auto pools created in init! start with one thread's slots. Only here,
    // between init! and the first request, can the slots move without
    // invalidating a lease's pointer to a connection.
    std.debug.assert(leases.count() == 0);
    const count = connectionsPerOrigin(threads);
    if (count > connectionsPerOrigin(thread_count)) {
        // The last init! request may have finished long before init! returned.
        // A pool with no unexpired connections needs no additional slots.
        if (now) |value| closeExpiredIdle(value);
    }
    for (origins.items) |item| {
        const pool = item orelse continue;
        const previous = pool.connections.len;
        if (previous == count) continue;
        std.debug.assert(previous < count and pool.waiters.items.len == 0);
        pool.connections = try std.heap.smp_allocator.realloc(pool.connections, count);
        @memset(pool.connections[previous..], .{});
    }
    thread_count = threads;
    origin_limits_frozen = true;
}

fn connectionsPerOrigin(threads: usize) usize {
    return origin_limits.connections_per_origin orelse default_connections_per_origin * threads;
}

fn idleOriginConnections() usize {
    return origin_limits.idle_connections orelse default_idle_origin_connections * thread_count;
}

/// Stops the request at this effect when its client went, or the worker
/// drains, while it waited writing its body, once the effect
/// has cleaned up.
pub fn hostedTcpAcquireOrigin(options: abi.HostTcpAcquire_originArgs) callconv(std.builtin.CallingConvention.c) abi.HostTcpAcquired {
    const result = hostedTcpAcquireOriginInner(options);
    fiber_wait.stopIfStreamEnds();
    return result;
}

fn hostedTcpAcquireOriginInner(options: abi.HostTcpAcquire_originArgs) abi.HostTcpAcquired {
    var roc_host = rocHost();
    defer options.decref(&roc_host);
    const host = options.host.asSlice();
    if (host.len == 0 or host.len >= 256 or options.port == 0) return acquired(.ConnectFailed, 0);
    const bundle = bundleOf(options.tls, options.ca_file.asSlice()) catch return acquired(.TlsFailed, 0);
    const deadline = tcp.Deadline.afterMilliseconds(options.timeout_milliseconds) catch return acquired(.Busy, 0);
    const now = tcp.monotonicNanoseconds() catch null;
    state_lock.lock();
    if (now) |value| closeExpiredIdle(value);
    const found = findOrigin(host, options.port, bundle) orelse
        (makeOrigin(host, options.port, bundle) catch {
            state_lock.unlock();
            return acquired(.Busy, 0);
        });
    const result = lend(found.pool, maximum_pools + found.index, deadline, deadline, options.reuse_idle);
    state_lock.lock();
    dropOriginIfUnused(found.index);
    state_lock.unlock();
    return result;
}

const FoundOrigin = struct { pool: *Pool, index: usize };

fn findOrigin(host: []const u8, port: u16, bundle: ?*std.crypto.Certificate.Bundle) ?FoundOrigin {
    for (origins.items, 0..) |item, index| {
        const pool = item orelse continue;
        if (pool.port == port and pool.bundle == bundle and std.mem.eql(u8, pool.host, host)) return .{ .pool = pool, .index = index };
    }
    return null;
}

fn makeOrigin(host: []const u8, port: u16, bundle: ?*std.crypto.Certificate.Bundle) error{ OutOfMemory, TooMany }!FoundOrigin {
    origin_limits_frozen = true;
    const index = for (origins.items, 0..) |item, index| {
        if (item == null) break index;
    } else blk: {
        if (origins.items.len >= maximum_origins) return error.TooMany;
        try origins.append(std.heap.smp_allocator, null);
        break :blk origins.items.len - 1;
    };
    const pool = try std.heap.smp_allocator.create(Pool);
    errdefer std.heap.smp_allocator.destroy(pool);
    const connections = try std.heap.smp_allocator.alloc(Connection, connectionsPerOrigin(thread_count));
    errdefer std.heap.smp_allocator.free(connections);
    @memset(connections, .{});
    const stored_host = try std.heap.smp_allocator.dupe(u8, host);
    pool.* = .{
        .host = stored_host,
        .port = port,
        .origin = true,
        .bundle = bundle,
        .tls_later = false,
        .connect_timeout_milliseconds = 0,
        .acquire_timeout_milliseconds = 0,
        .connections = connections,
    };
    origins.items[index] = pool;
    return .{ .pool = pool, .index = index };
}

/// Frees an origin pool with no connections and no waiters.
fn dropOriginIfUnused(index: usize) void {
    const pool = origins.items[index] orelse return;
    if (pool.waiters.items.len != 0) return;
    for (pool.connections) |connection| {
        if (connection.state != .empty) return;
    }
    pool.waiters.deinit(std.heap.smp_allocator);
    std.heap.smp_allocator.free(pool.connections);
    std.heap.smp_allocator.free(pool.host);
    std.heap.smp_allocator.destroy(pool);
    origins.items[index] = null;
}

/// Check idle time before growing origin pools at startup and when lending
/// or returning an origin connection. An expired socket can remain open
/// until the next check.
fn closeExpiredIdle(now: u64) void {
    for (origins.items, 0..) |item, index| {
        const pool = item orelse continue;
        for (pool.connections) |*connection| {
            if (connection.state == .idle and now -| connection.idle_since >= origin_limits.idle_nanoseconds) connection.close();
        }
        dropOriginIfUnused(index);
    }
}

/// Closes the oldest idle origin connections beyond the limit across all
/// origins.
fn closeExcessIdle() void {
    while (true) {
        var count: usize = 0;
        var oldest: ?*Connection = null;
        var oldest_index: usize = 0;
        for (origins.items, 0..) |item, index| {
            const pool = item orelse continue;
            for (pool.connections) |*connection| {
                if (connection.state != .idle) continue;
                count += 1;
                if (oldest == null or connection.idle_since < oldest.?.idle_since) {
                    oldest = connection;
                    oldest_index = index;
                }
            }
        }
        if (count <= idleOriginConnections()) return;
        oldest.?.close();
        dropOriginIfUnused(oldest_index);
    }
}

pub fn hostedTcpRelease(handle: u64) callconv(std.builtin.CallingConvention.c) void {
    state_lock.lock();
    defer state_lock.unlock();
    const lease = leases.get(handle) orelse return;
    lease.pool.noteReturned(lease.connection);
    if (lease.connection.broken) {
        lease.connection.close();
    } else {
        lease.connection.endLease();
        lease.connection.clearScopes();
        lease.connection.state = State.idle;
        lease.connection.new = false;
        lease.connection.holder = null;
        lease.connection.lent_at = 0;
    }
    lease.pool.wakeOne();
    if (!lease.pool.origin) return;
    // A pool with waiters keeps its connections: one of them takes this one.
    const now = tcp.monotonicNanoseconds() catch 0;
    lease.connection.idle_since = now;
    if (now != 0) closeExpiredIdle(now);
    closeExcessIdle();
    dropOriginIfUnused(lease.pool_index - maximum_pools);
}

/// Closes the connections lent to a request that crashed: its Roc code will
/// not release them, and what was half sent on them is unknown.
pub fn closeHeldBy(target: *fiber.Fiber) void {
    state_lock.lock();
    defer state_lock.unlock();
    for (0..maximum_pools + origins.items.len) |pool_index| {
        const pool = poolAt(pool_index) orelse continue;
        var closed = false;
        for (pool.connections) |*connection| {
            if (connection.state != .lent or connection.holder != target) continue;
            pool.noteReturned(connection);
            connection.close();
            pool.wakeOne();
            closed = true;
        }
        if (closed and pool.origin) dropOriginIfUnused(pool_index - maximum_pools);
    }
}

pub fn hostedTcpIsNew(handle: u64) callconv(std.builtin.CallingConvention.c) bool {
    const lease = leaseOf(handle) orelse return false;
    return lease.connection.new;
}

pub fn hostedTcpOpenScope(handle: u64) callconv(std.builtin.CallingConvention.c) u64 {
    const lease = leaseOf(handle) orelse return 0;
    return lease.connection.openScope();
}

pub fn hostedTcpCloseScope(handle: u64, id: u64) callconv(std.builtin.CallingConvention.c) void {
    const lease = leaseOf(handle) orelse return;
    lease.connection.closeScope(id);
}

pub fn hostedTcpScopeActive(handle: u64, id: u64) callconv(std.builtin.CallingConvention.c) bool {
    const lease = leaseOf(handle) orelse return false;
    return std.mem.indexOfScalar(u64, lease.connection.scopes.items, id) != null;
}

pub fn hostedTcpDiscard(handle: u64) callconv(std.builtin.CallingConvention.c) void {
    const lease = leaseOf(handle) orelse return;
    lease.connection.broken = true;
}

fn sendBytes(connection: *Connection, bytes: []const u8, timeout_milliseconds: u64) abi.HostTcpSent {
    const deadline = tcp.Deadline.afterMilliseconds(timeout_milliseconds) catch {
        connection.broken = true;
        return .failed;
    };
    const status: abi.HostTcpSent = if (connection.session) |session| blk: {
        const before = session.bytesSent();
        session.setDeadline(deadline);
        session.writeAll(bytes) catch |err| {
            if (session.bytesSent() == before) break :blk .unsent;
            break :blk switch (err) {
                error.Timeout => .timed_out,
                error.Closed => .closed,
                else => .failed,
            };
        };
        break :blk .sent;
    } else blk: {
        var sent: usize = 0;
        tcp.sendAllCounting(connection.socket, bytes, deadline, &sent) catch |err| {
            if (sent == 0) break :blk .unsent;
            break :blk switch (err) {
                error.SendTimeout => .timed_out,
                else => .failed,
            };
        };
        break :blk .sent;
    };
    // A partial write leaves the protocol in an unknown state.
    if (status != .sent) connection.broken = true;
    return status;
}

fn sliceOf(list: abi.RocListWith(u8, false)) []const u8 {
    return if (list.elements_ptr) |pointer| pointer[0..list.len()] else &.{};
}

/// Stops the request at this effect when its client went, or the worker
/// drains, while it waited writing its body, once the effect
/// has cleaned up.
pub fn hostedTcpWrite(handle: u64, bytes: abi.RocListWith(u8, false), timeout_milliseconds: u64) callconv(std.builtin.CallingConvention.c) abi.HostTcpSent {
    const result = hostedTcpWriteInner(handle, bytes, timeout_milliseconds);
    fiber_wait.stopIfStreamEnds();
    return result;
}

fn hostedTcpWriteInner(handle: u64, bytes: abi.RocListWith(u8, false), timeout_milliseconds: u64) abi.HostTcpSent {
    var roc_host = rocHost();
    defer bytes.decref(&roc_host);
    const lease = leaseOf(handle) orelse return .released;
    return sendBytes(lease.connection, sliceOf(bytes), timeout_milliseconds);
}

/// Stops the request at this effect when its client went, or the worker
/// drains, while it waited writing its body, once the effect
/// has cleaned up.
pub fn hostedTcpWriteDerived(handle: u64, secret_handle: u64, program: abi.RocListWith(u8, false), timeout_milliseconds: u64) callconv(std.builtin.CallingConvention.c) abi.HostTcpSent {
    const result = hostedTcpWriteDerivedInner(handle, secret_handle, program, timeout_milliseconds);
    fiber_wait.stopIfStreamEnds();
    return result;
}

/// Writes what a secret expression computes, without the bytes passing
/// through Roc (D14). Unlike `Secret.derive!`, the bytes may contain the
/// secret, since they go only to the server.
fn hostedTcpWriteDerivedInner(handle: u64, secret_handle: u64, program: abi.RocListWith(u8, false), timeout_milliseconds: u64) abi.HostTcpSent {
    var roc_host = rocHost();
    defer program.decref(&roc_host);
    const lease = leaseOf(handle) orelse return .released;
    const bytes = secret.evaluateForWrite(secret_handle, sliceOf(program)) orelse return .refused;
    defer {
        std.crypto.secureZero(u8, bytes);
        std.heap.smp_allocator.free(bytes);
    }
    return sendBytes(lease.connection, bytes, timeout_milliseconds);
}

/// Stops the request at this effect when its client went, or the worker
/// drains, while it waited writing its body, once the effect
/// has cleaned up.
pub fn hostedTcpRead(handle: u64, maximum_bytes: u64, timeout_milliseconds: u64) callconv(std.builtin.CallingConvention.c) abi.HostTcpReceived {
    const result = hostedTcpReadInner(handle, maximum_bytes, timeout_milliseconds);
    fiber_wait.stopIfStreamEnds();
    return result;
}

fn hostedTcpReadInner(handle: u64, maximum_bytes: u64, timeout_milliseconds: u64) abi.HostTcpReceived {
    const lease = leaseOf(handle) orelse return received(.Released);
    const connection = lease.connection;
    // Over the worker's memory limit: read nothing more. The protocol
    // on this connection stops mid-way, so it is not reused.
    if (request_memory.overLimit()) {
        connection.broken = true;
        warnOverloaded();
        return received(.Overloaded);
    }
    if (maximum_bytes == 0) return receivedBytes(abi.RocListWith(u8, false).empty());
    const deadline = tcp.Deadline.afterMilliseconds(timeout_milliseconds) catch {
        connection.broken = true;
        return received(.Failed);
    };
    var buffer: [maximum_read_bytes]u8 = undefined;
    const limit: usize = @intCast(@min(buffer.len, maximum_bytes));
    const count: usize = if (connection.session) |session| blk: {
        session.setDeadline(deadline);
        break :blk session.read(buffer[0..limit]) catch |err| {
            connection.broken = true;
            return received(switch (err) {
                error.Timeout => .TimedOut,
                error.Closed => .Closed,
                else => .Failed,
            });
        };
    } else tcp.receiveUntil(connection.socket, buffer[0..limit], deadline) catch |err| {
        connection.broken = true;
        return received(if (err == error.ReceiveTimeout) .TimedOut else .Failed);
    };
    if (count == 0) {
        connection.broken = true;
        return received(.Closed);
    }
    var roc_host = rocHost();
    const list = request_bridge.rocByteListFromSliceChecked(
        buffer[0..count],
        .{ .roc_host = &roc_host, .try_alloc = runtime.tryAllocWithHost },
    ) catch {
        connection.broken = true;
        return received(.Failed);
    };
    return receivedBytes(list);
}

fn receivedBytes(list: abi.RocListWith(u8, false)) abi.HostTcpReceived {
    var result: abi.HostTcpReceived = undefined;
    result.tag = abi.HostTcpReceivedTag.Bytes;
    const payload: *abi.RocListWith(u8, false) = @ptrCast(@alignCast(&result.payload));
    payload.* = list;
    return result;
}

/// Stops the request at this effect when its client went, or the worker
/// drains, while it waited writing its body, once the effect
/// has cleaned up.
pub fn hostedTcpStartTls(handle: u64, timeout_milliseconds: u64) callconv(std.builtin.CallingConvention.c) abi.HostTcpStarted {
    const result = hostedTcpStartTlsInner(handle, timeout_milliseconds);
    fiber_wait.stopIfStreamEnds();
    return result;
}

/// Runs the TLS handshake a `tls_later` pool left for the client to start.
fn hostedTcpStartTlsInner(handle: u64, timeout_milliseconds: u64) abi.HostTcpStarted {
    const lease = leaseOf(handle) orelse return .released;
    const connection = lease.connection;
    const bundle = lease.pool.bundle orelse return .failed;
    if (!lease.pool.tls_later or connection.session != null) return .failed;
    const deadline = tcp.Deadline.afterMilliseconds(timeout_milliseconds) catch return .failed;
    connection.session = tls.Session.connect(connection.socket, lease.pool.host, bundle, deadline) catch |err| {
        connection.broken = true;
        return switch (err) {
            error.Timeout => .timed_out,
            error.Closed => .closed,
            error.TlsFailed => .tls_failed,
            else => .failed,
        };
    };
    return .started;
}

/// Says once per second at most that reads are refused, with the numbers.
fn warnOverloaded() void {
    const now = tcp.monotonicNanoseconds() catch return;
    const last = last_overload_warning.load(std.builtin.AtomicOrder.monotonic);
    if (now -| last < std.time.ns_per_s and last != 0) return;
    if (last_overload_warning.cmpxchgStrong(last, now, std.builtin.AtomicOrder.monotonic, std.builtin.AtomicOrder.monotonic) != null) return;
    var buffer: [160]u8 = undefined;
    const message = std.fmt.bufPrint(&buffer, "requests hold {d} bytes, over Server.Limits.request_memory ({d}); refusing reads", .{
        request_memory.current(),
        request_memory.limit(),
    }) catch return;
    @import("../diagnostics.zig").warning(message);
}

var last_overload_warning = std.atomic.Value(u64).init(0);

fn received(tag: abi.HostTcpReceivedTag) abi.HostTcpReceived {
    var result: abi.HostTcpReceived = undefined;
    result.payload = std.mem.zeroes(@TypeOf(result.payload));
    result.tag = tag;
    return result;
}

test "a stopped pool waiter leaves the queue before the acquire deadline" {
    const Probe = struct {
        fn run(_: *fiber.Fiber) void {
            _ = hostedTcpAcquire(1);
        }
    };
    var connections = [_]Connection{.{ .state = State.lent }};
    var pool = Pool{
        .host = &.{},
        .port = 1,
        .bundle = null,
        .tls_later = false,
        .connect_timeout_milliseconds = 1,
        .acquire_timeout_milliseconds = 60_000,
        .connections = &connections,
    };
    pools[0] = &pool;
    defer pools[0] = null;
    defer pool.waiters.deinit(std.heap.smp_allocator);
    const previous = tcp.fiber_wait;
    tcp.fiber_wait = fiber_wait.waitSocketHook;
    defer tcp.fiber_wait = previous;
    const target = try fiber.Fiber.create();
    defer target.destroy();
    for ([_]fiber.Stop{ fiber.Stop.drained, fiber.Stop.client_gone }) |stop| {
        for ([_]bool{ false, true }) |release_before_stop| {
            target.prepare(Probe.run, null);
            fiber.resumeFiber(target);
            try std.testing.expectEqual(@as(usize, 1), pool.waiters.items.len);
            var next: fiber.Fiber = undefined;
            next.wait_serial = 1;
            next.wait.expires_at_nanoseconds = 100;
            try pool.waiters.append(std.heap.smp_allocator, .{ .target = &next, .serial = next.wait_serial });
            if (release_before_stop) pool.wakeOne();
            fiber_wait.wakeStopped(target, target.wait_serial, stop);
            fiber.resumeFiber(target);
            try std.testing.expect(target.cancelled);
            try std.testing.expectEqual(@as(usize, 1), pool.waiters.items.len);
            try std.testing.expectEqual(@as(u64, if (release_before_stop) 0 else 100), next.wait.expires_at_nanoseconds);
            _ = pool.removeWaiter(&next);
        }
    }
}

test "TCP lease registration failure passes the wake to the next waiter" {
    var failing = std.testing.FailingAllocator.init(std.testing.allocator, .{ .fail_index = 0 });
    const saved = leases;
    leases = @TypeOf(leases).init(failing.allocator());
    defer {
        leases.deinit();
        leases = saved;
    }
    var connections = [_]Connection{.{}};
    var pool = Pool{ .host = &.{}, .port = 1, .bundle = null, .tls_later = false, .connect_timeout_milliseconds = 1, .acquire_timeout_milliseconds = 1, .connections = &connections };
    pools[0] = &pool;
    defer pools[0] = null;
    var next: fiber.Fiber = undefined;
    next.wait_serial = 1;
    next.wait.expires_at_nanoseconds = 100;
    defer pool.waiters.deinit(std.testing.allocator);
    try pool.waiters.append(std.testing.allocator, .{ .target = &next, .serial = next.wait_serial });
    const previous = last_handle;
    try std.testing.expectEqual(abi.HostTcpAcquiredTag.Busy, hostedTcpAcquire(1).tag);
    try std.testing.expectEqual(@as(u64, 0), next.wait.expires_at_nanoseconds);
    try std.testing.expectEqual(previous, last_handle);
    try std.testing.expectEqual(@as(u32, 0), leases.count());
    try std.testing.expectEqual(State.empty, connections[0].state);
    try std.testing.expectEqual(@as(u64, 0), connections[0].handle);

    failing.fail_index = std.math.maxInt(usize);
    const handle = try beginLease(&pool, 0, &connections[0]);
    defer connections[0].close();
    try std.testing.expectEqual(&connections[0], leaseOf(handle).?.connection);
}

test "a zero-byte TCP read needs a live lease and memory headroom but no socket" {
    defer clearOrigins();
    const found = try makeOrigin("a.example", 443, null);
    const connection = &found.pool.connections[0];
    const handle = try beginLease(found.pool, maximum_pools + found.index, connection);

    const result = hostedTcpRead(handle, 0, 0);
    try std.testing.expectEqual(abi.HostTcpReceivedTag.Bytes, result.tag);
    try std.testing.expectEqual(abi.RocListWith(u8, false).empty(), result.payload_bytes());
    try std.testing.expect(!connection.broken);

    const saved = request_memory.limit();
    defer request_memory.setLimit(saved);
    // Suppress the expected overload warning without changing the next test's rate limit.
    const last_warning = last_overload_warning.swap(std.math.maxInt(u64), std.builtin.AtomicOrder.monotonic);
    defer last_overload_warning.store(last_warning, std.builtin.AtomicOrder.monotonic);
    request_memory.setLimit(request_memory.current());
    try std.testing.expectEqual(abi.HostTcpReceivedTag.Overloaded, hostedTcpRead(handle, 0, 0).tag);
    try std.testing.expect(connection.broken);
    hostedTcpRelease(handle);
    try std.testing.expectEqual(abi.HostTcpReceivedTag.Released, hostedTcpRead(handle, 0, 0).tag);
}

test "TCP lease registration is removed when opening an origin connection fails" {
    defer clearOrigins();
    // The resolver rejects an embedded NUL before any network operation.
    const found = try makeOrigin("bad\x00host", 443, null);
    const index = maximum_pools + found.index;
    const before = last_handle;
    const deadline = tcp.Deadline.fromNow(0, 1);
    state_lock.lock();
    const result = lend(found.pool, index, deadline, deadline, true);
    try std.testing.expectEqual(abi.HostTcpAcquiredTag.ResolveFailed, result.tag);
    try std.testing.expectEqual(before + 1, last_handle);
    try std.testing.expect(leaseOf(last_handle) == null);
    try std.testing.expectEqual(State.empty, found.pool.connections[0].state);
    dropOriginIfUnused(found.index);
    try std.testing.expect(poolAt(index) == null);
}

test "TCP leases preserve high slot indices and stop before handle reuse" {
    const count = 65_538;
    const connections = try std.testing.allocator.alloc(Connection, count);
    defer std.testing.allocator.free(connections);
    @memset(connections, .{});
    var pool = Pool{ .host = &.{}, .port = 1, .bundle = null, .tls_later = false, .connect_timeout_milliseconds = 1, .acquire_timeout_milliseconds = 1, .connections = connections };
    const saved = last_handle;
    defer last_handle = saved;
    last_handle = std.math.maxInt(u64) - 3;
    try std.testing.expect(leaseOf(0) == null);
    for ([_]usize{ 65_535, 65_536, 65_537 }, 0..) |slot, i| {
        const handle = try beginLease(&pool, 0, &connections[slot]);
        defer connections[slot].close();
        try std.testing.expectEqual(std.math.maxInt(u64) - 2 + @as(u64, i), handle);
        try std.testing.expectEqual(&connections[slot], leaseOf(handle).?.connection);
        hostedTcpRelease(handle);
        try std.testing.expect(leaseOf(handle) == null);
    }
    try std.testing.expectError(error.Busy, beginLease(&pool, 0, &connections[0]));
    try std.testing.expectEqual(State.empty, connections[0].state);
}

test "scopes end independently and cannot revive in a sibling or a later lease" {
    var connections = [_]Connection{.{}};
    var pool = Pool{
        .host = &.{},
        .port = 1,
        .bundle = null,
        .tls_later = false,
        .connect_timeout_milliseconds = 1,
        .acquire_timeout_milliseconds = 1,
        .connections = &connections,
    };
    pools[0] = &pool;
    defer pools[0] = null;
    defer connections[0].close();
    const handle = try beginLease(&pool, 0, &connections[0]);
    const outer = hostedTcpOpenScope(handle);
    const inner = hostedTcpOpenScope(handle);
    try std.testing.expect(outer != 0 and inner != 0);
    try std.testing.expect(hostedTcpScopeActive(handle, outer));
    try std.testing.expect(hostedTcpScopeActive(handle, inner));
    hostedTcpCloseScope(handle, inner);
    try std.testing.expect(!hostedTcpScopeActive(handle, inner));
    try std.testing.expect(hostedTcpScopeActive(handle, outer));
    const sibling = hostedTcpOpenScope(handle);
    try std.testing.expect(sibling != inner);
    try std.testing.expect(!hostedTcpScopeActive(handle, inner));
    hostedTcpCloseScope(handle, outer);
    try std.testing.expect(!hostedTcpScopeActive(handle, sibling));
    const remaining = hostedTcpOpenScope(handle);
    hostedTcpRelease(handle);
    try std.testing.expectEqual(@as(usize, 0), connections[0].scopes.capacity);
    try std.testing.expect(!hostedTcpScopeActive(handle, remaining));
    const later_handle = try beginLease(&pool, 0, &connections[0]);
    const later_scope = hostedTcpOpenScope(later_handle);
    try std.testing.expect(hostedTcpScopeActive(later_handle, later_scope));
    try std.testing.expect(!hostedTcpScopeActive(handle, later_scope));
    try std.testing.expect(!hostedTcpScopeActive(later_handle, remaining));
}

test "scope identifiers stop at their upper bound instead of wrapping" {
    var connection = Connection{ .next_scope = std.math.maxInt(u64) - 2 };
    defer connection.close();
    // The last two representable IDs are valid; a further request must
    // fail, since reusing an old ID could revive an escaped scope.
    try std.testing.expectEqual(std.math.maxInt(u64) - 1, connection.openScope());
    try std.testing.expectEqual(std.math.maxInt(u64), connection.openScope());
    try std.testing.expectEqual(@as(u64, 0), connection.openScope());
}

fn testIdleOrigin(host: []const u8, idle_since: []const u64) !FoundOrigin {
    const found = try makeOrigin(host, 443, null);
    for (idle_since, 0..) |since, slot| {
        found.pool.connections[slot] = .{ .state = State.idle, .idle_since = since };
    }
    return found;
}

fn clearOrigins() void {
    for (origins.items, 0..) |item, index| {
        const pool = item orelse continue;
        for (pool.connections) |*connection| connection.close();
        dropOriginIfUnused(index);
    }
    origins.clearRetainingCapacity();
    origin_limits_frozen = false;
}

fn fixedOriginLimits(connections: u64, idle: u64) abi.HostTcpConfigure_originsArgs {
    return .{
        .connections_per_origin = connections,
        .connections_auto = false,
        .idle_connections = idle,
        .idle_auto = false,
        .idle_timeout_milliseconds = 1000,
    };
}

test "startup freezes automatic origin limits without explicit configuration" {
    const previous = origin_limits;
    const previous_threads = thread_count;
    defer origin_limits = previous;
    defer thread_count = previous_threads;
    defer clearOrigins();

    try setThreads(2);
    try std.testing.expect(!hostedTcpConfigureOrigins(fixedOriginLimits(1, 0)));
    const found = try makeOrigin("a.example", 443, null);
    try std.testing.expectEqual(@as(usize, 128), found.pool.connections.len);
    try std.testing.expectEqual(@as(usize, 200), idleOriginConnections());
}

test "startup scales automatic origin pools retained from init to the same size as new pools" {
    const previous_threads = thread_count;
    const now = 1_000 * std.time.ns_per_s;
    for ([_]usize{ 1, 2 }) |threads| {
        defer thread_count = previous_threads;
        defer clearOrigins();

        // A closed origin can leave a gap between two pools with idle connections.
        const first = try testIdleOrigin("a.example", &.{now - 1});
        const gap = try makeOrigin("b.example", 443, null);
        const last = try testIdleOrigin("c.example", &.{now});
        dropOriginIfUnused(gap.index);
        var sockets: [2]c_int = undefined;
        try std.testing.expectEqual(@as(c_int, 0), std.c.socketpair(std.c.AF.UNIX, std.c.SOCK.STREAM, 0, &sockets));
        defer tcp.closeSocket(sockets[1]);
        first.pool.connections[0].socket = sockets[0];

        try std.testing.expectEqual(@as(usize, 64), first.pool.connections.len);
        try setThreadsAt(threads, now);
        try std.testing.expect(origins.items[gap.index] == null);

        const fresh = try makeOrigin("d.example", 443, null);
        try std.testing.expectEqual(64 * threads, fresh.pool.connections.len);
        for ([_]FoundOrigin{ first, last }, now - 1..) |found, since| {
            const pool = poolAt(maximum_pools + found.index).?;
            try std.testing.expectEqual(found.pool, pool);
            try std.testing.expectEqual(fresh.pool.connections.len, pool.connections.len);
            try std.testing.expectEqual(State.idle, pool.connections[0].state);
            try std.testing.expectEqual(since, pool.connections[0].idle_since);
            for (pool.connections[64..]) |slot| {
                try std.testing.expectEqual(State.empty, slot.state);
                try std.testing.expectEqual(@as(tcp.Socket, -1), slot.socket);
                try std.testing.expect(slot.session == null);
            }
        }

        const deadline = tcp.Deadline.fromNow(0, 1);
        state_lock.lock();
        const result = lend(first.pool, maximum_pools + first.index, deadline, deadline, true);
        try std.testing.expectEqual(abi.HostTcpAcquiredTag.Lent, result.tag);
        try std.testing.expectEqual(sockets[0], first.pool.connections[0].socket);
        try std.testing.expect(!first.pool.connections[0].new);
        hostedTcpRelease(first.pool.connections[0].handle);
    }
}

test "startup drops expired origins before growth and preserves unexpired connections" {
    const previous_threads = thread_count;
    defer thread_count = previous_threads;
    defer clearOrigins();

    const now = 1_000 * std.time.ns_per_s;
    const cutoff = now - origin_limits.idle_nanoseconds;
    const expired = try testIdleOrigin("a.example", &.{ cutoff - 1, cutoff });
    const mixed = try testIdleOrigin("b.example", &.{ cutoff, cutoff + 1 });
    try setThreadsAt(2, now);

    try std.testing.expect(origins.items[expired.index] == null);
    try std.testing.expectEqual(@as(usize, 128), mixed.pool.connections.len);
    try std.testing.expectEqual(State.empty, mixed.pool.connections[0].state);
    try std.testing.expectEqual(State.idle, mixed.pool.connections[1].state);
    try std.testing.expectEqual(cutoff + 1, mixed.pool.connections[1].idle_since);
}

test "startup keeps fixed origin limits for pools retained from init" {
    const previous = origin_limits;
    const previous_threads = thread_count;
    defer origin_limits = previous;
    defer thread_count = previous_threads;
    defer clearOrigins();

    try std.testing.expect(hostedTcpConfigureOrigins(fixedOriginLimits(1, 1)));
    const found = try testIdleOrigin("a.example", &.{1});
    try setThreads(2);
    try std.testing.expectEqual(@as(usize, 1), found.pool.connections.len);
    try std.testing.expectEqual(@as(usize, 1), idleOriginConnections());
}

test "startup validates and freezes fixed origin limits before the first pool" {
    const previous = origin_limits;
    const previous_threads = thread_count;
    defer origin_limits = previous;
    defer thread_count = previous_threads;

    // Fixed counts apply to the whole process. Each ceiling scales with its thread count.
    for ([_]usize{ 1, 2 }) |threads| {
        const connections = 1024 * threads;
        const idle = 65_536 * threads;
        const Case = struct { connections: usize, idle: usize, valid: bool };
        for ([_]Case{
            .{ .connections = connections - 1, .idle = idle - 1, .valid = true },
            .{ .connections = connections, .idle = idle, .valid = true },
            .{ .connections = connections + 1, .idle = idle, .valid = false },
            .{ .connections = connections, .idle = idle + 1, .valid = false },
        }) |case| {
            defer clearOrigins();
            try std.testing.expect(hostedTcpConfigureOrigins(fixedOriginLimits(case.connections, case.idle)));
            if (!case.valid) {
                try std.testing.expectError(error.OriginLimitsTooLarge, setThreads(threads));
                continue;
            }
            try setThreads(threads);
            try std.testing.expect(!hostedTcpConfigureOrigins(fixedOriginLimits(1, 0)));
            try std.testing.expect(!hostedTcpConfigureOrigins(fixedOriginLimits(connections + 1, idle + 1)));
            try std.testing.expectEqual(case.connections, connectionsPerOrigin(thread_count));
            try std.testing.expectEqual(case.idle, idleOriginConnections());
        }
    }
}

test "origin limits stay fixed after the last pool is dropped" {
    const previous = origin_limits;
    defer origin_limits = previous;
    defer clearOrigins();
    const options = fixedOriginLimits(1, 0);
    try std.testing.expect(hostedTcpConfigureOrigins(options));
    const found = try makeOrigin("a.example", 443, null);
    try std.testing.expect(!hostedTcpConfigureOrigins(options));
    dropOriginIfUnused(found.index);
    try std.testing.expect(origins.items[found.index] == null);
    try std.testing.expect(!hostedTcpConfigureOrigins(options));
}

test "origin pools are found by host, port, and CA, and dropped when empty" {
    defer clearOrigins();
    const first = try testIdleOrigin("a.example", &.{1});
    try std.testing.expectEqual(first.pool, findOrigin("a.example", 443, null).?.pool);
    try std.testing.expectEqual(@as(?FoundOrigin, null), findOrigin("a.example", 80, null));
    try std.testing.expectEqual(@as(?FoundOrigin, null), findOrigin("b.example", 443, null));
    try std.testing.expectEqual(first.pool, poolAt(maximum_pools + first.index).?);

    // A pool with an idle connection stays; once empty it goes, and its
    // index is reused.
    dropOriginIfUnused(first.index);
    try std.testing.expect(findOrigin("a.example", 443, null) != null);
    first.pool.connections[0].close();
    dropOriginIfUnused(first.index);
    try std.testing.expectEqual(@as(?FoundOrigin, null), findOrigin("a.example", 443, null));
    const second = try makeOrigin("b.example", 443, null);
    try std.testing.expectEqual(first.index, second.index);
    dropOriginIfUnused(second.index);
}

test "abandoning a TCP lease closes its socket and preserves a sibling lease" {
    defer clearOrigins();
    const found = try makeOrigin("a.example", 443, null);
    var owner: fiber.Fiber = undefined;
    var sibling: fiber.Fiber = undefined;
    var sockets: [2]c_int = undefined;
    try std.testing.expectEqual(@as(c_int, 0), std.c.socketpair(std.c.AF.UNIX, std.c.SOCK.STREAM, 0, &sockets));
    const slots = found.pool.connections;
    slots[0].socket = sockets[0];
    slots[1].socket = sockets[1];
    const index = maximum_pools + found.index;
    const first_handle = try beginLease(found.pool, index, &slots[0]);
    const sibling_handle = try beginLease(found.pool, index, &slots[1]);
    slots[0].holder = &owner;
    slots[1].holder = &sibling;
    try std.testing.expect(hostedTcpOpenScope(first_handle) != 0);
    const scope = hostedTcpOpenScope(sibling_handle);
    try std.testing.expect(scope != 0);

    closeHeldBy(&owner);
    try std.testing.expect(leaseOf(first_handle) == null);
    try std.testing.expect(hostedTcpScopeActive(sibling_handle, scope));
    try std.testing.expectEqual(@as(usize, 0), slots[0].scopes.capacity);
    // EOF on the surviving peer proves the abandoned descriptor was closed.
    var byte: [1]u8 = undefined;
    try std.testing.expectEqual(@as(isize, 0), std.c.recv(sockets[1], &byte, 1, std.c.MSG.DONTWAIT));

    closeHeldBy(&owner);
    try std.testing.expect(hostedTcpScopeActive(sibling_handle, scope));
    hostedTcpDiscard(sibling_handle);
    hostedTcpRelease(sibling_handle);
    try std.testing.expect(poolAt(index) == null);
}

test "idle origin connections close after the idle limit" {
    defer clearOrigins();
    const now = 1_000 * std.time.ns_per_s;
    const found = try testIdleOrigin("a.example", &.{ now - origin_limits.idle_nanoseconds, now - origin_limits.idle_nanoseconds + 1 });
    closeExpiredIdle(now);
    try std.testing.expectEqual(State.empty, found.pool.connections[0].state);
    try std.testing.expectEqual(State.idle, found.pool.connections[1].state);
    closeExpiredIdle(now + 1);
    try std.testing.expectEqual(@as(?FoundOrigin, null), findOrigin("a.example", 443, null));
}

test "idle origin connections beyond the limit close oldest first, across origins" {
    defer clearOrigins();
    var older: [default_connections_per_origin]u64 = undefined;
    for (&older, 0..) |*since, index| since.* = 100 + index;
    var newer: [default_idle_origin_connections - default_connections_per_origin + 2]u64 = undefined;
    for (&newer, 0..) |*since, index| since.* = 1_000 + index;
    const a = try testIdleOrigin("a.example", &older);
    const b = try testIdleOrigin("b.example", &newer);
    closeExcessIdle();
    try std.testing.expectEqual(State.empty, a.pool.connections[0].state);
    try std.testing.expectEqual(State.empty, a.pool.connections[1].state);
    try std.testing.expectEqual(State.idle, a.pool.connections[2].state);
    for (b.pool.connections[0..newer.len]) |connection| try std.testing.expectEqual(State.idle, connection.state);
}

test "a woken waiter stays listed until it runs, and each wake picks the next" {
    var connections = [_]Connection{.{}};
    var pool = Pool{
        .host = &.{},
        .port = 1,
        .bundle = null,
        .tls_later = false,
        .connect_timeout_milliseconds = 1,
        .acquire_timeout_milliseconds = 1,
        .connections = &connections,
    };
    defer pool.waiters.deinit(std.heap.smp_allocator);
    var first: fiber.Fiber = undefined;
    var second: fiber.Fiber = undefined;
    first.wait_serial = 3;
    second.wait_serial = 7;
    first.wait.expires_at_nanoseconds = 5;
    second.wait.expires_at_nanoseconds = 5;
    try pool.waiters.append(std.heap.smp_allocator, .{ .target = &first, .serial = 3 });
    try pool.waiters.append(std.heap.smp_allocator, .{ .target = &second, .serial = 7 });
    pool.wakeOne();
    try std.testing.expectEqual(@as(u64, 0), first.wait.expires_at_nanoseconds);
    try std.testing.expectEqual(@as(u64, 5), second.wait.expires_at_nanoseconds);
    try std.testing.expectEqual(@as(usize, 2), pool.waiters.items.len);
    pool.wakeOne();
    try std.testing.expectEqual(@as(u64, 0), second.wait.expires_at_nanoseconds);
    pool.wakeOne();
}

test "removing before at or after the next waiter preserves wake order" {
    // The next waiter is index 1: remove its immediate predecessor, itself,
    // or its immediate successor. Removal may be a wake completion or timeout.
    for ([_]usize{ 0, 1, 2 }) |removed| {
        var pool = Pool{
            .host = &.{},
            .port = 1,
            .bundle = null,
            .tls_later = false,
            .connect_timeout_milliseconds = 1,
            .acquire_timeout_milliseconds = 1,
            .connections = &.{},
        };
        defer pool.waiters.deinit(std.heap.smp_allocator);
        var targets: [3]fiber.Fiber = undefined;
        for (&targets) |*target| {
            target.wait_serial = 1;
            target.wait.expires_at_nanoseconds = 5;
            try pool.waiters.append(std.heap.smp_allocator, .{ .target = target, .serial = 1 });
        }
        pool.wakeOne();
        _ = pool.removeWaiter(&targets[removed]);
        for (&targets, 0..) |*target, index| {
            if (index == removed or index == 0) continue;
            try std.testing.expectEqual(@as(u64, 5), target.wait.expires_at_nanoseconds);
            pool.wakeOne();
            try std.testing.expectEqual(@as(u64, 0), target.wait.expires_at_nanoseconds);
        }
        pool.wakeOne(); // All remaining entries are already woken.
        for (&targets) |*target| _ = pool.removeWaiter(target);
        try std.testing.expectEqual(@as(usize, 0), pool.waiters.items.len);
        targets[0].wait.expires_at_nanoseconds = 5;
        try pool.waiters.append(std.heap.smp_allocator, .{ .target = &targets[0], .serial = 1 });
        pool.wakeOne();
        try std.testing.expectEqual(@as(u64, 0), targets[0].wait.expires_at_nanoseconds);
    }
}

test "TCP release immediately wakes pool acquisition around a heartbeat" {
    const Release = enum { before_beat, during_beat, before_registration, after_registration, then_cancel };
    const Probe = struct {
        release_on_beat: ?u64 = null,
        beats: usize = 0,
        guard: fiber.StreamGuard = undefined,
        acquired_ok: bool = false,

        fn arm(_: *anyopaque, _: *fiber.Fiber, _: u64, _: bool) fiber.Stop {
            return fiber.Stop.none;
        }
        fn noop(_: *anyopaque) void {}
        fn beat(context: *anyopaque) bool {
            const probe: *@This() = @ptrCast(@alignCast(context));
            probe.beats += 1;
            if (probe.release_on_beat) |handle| hostedTcpRelease(handle);
            probe.guard.last_write_at = tcp.monotonicNanoseconds() catch unreachable;
            return true;
        }
        fn run(target: *fiber.Fiber) void {
            const probe: *@This() = @ptrCast(@alignCast(target.userdata.?));
            target.locals.stream_guard = &probe.guard;
            const result = hostedTcpAcquire(1);
            probe.acquired_ok = result.tag == abi.HostTcpAcquiredTag.Lent;
        }
    };
    const Poller = @import("../net/poller.zig").Poller;
    var poller = try Poller.init();
    defer poller.deinit();
    try poller.registerWake(std.math.maxInt(u64) - 1);
    var waits = @import("../scheduler.zig").Waits{ .poller = &poller };
    defer waits.deinit();
    const previous_waits = fiber_wait.waits;
    fiber_wait.waits = &waits;
    defer fiber_wait.waits = previous_waits;
    const previous_hook = tcp.fiber_wait;
    tcp.fiber_wait = fiber_wait.waitSocketHook;
    defer tcp.fiber_wait = previous_hook;
    var ready: std.ArrayList(*fiber.Fiber) = .empty;
    defer ready.deinit(std.testing.allocator);

    for ([_]Release{ Release.before_beat, Release.during_beat, Release.before_registration, Release.after_registration, Release.then_cancel }) |release| {
        ready.clearRetainingCapacity();
        var pair: [2]c_int = undefined;
        try std.testing.expectEqual(@as(c_int, 0), std.c.socketpair(std.c.AF.UNIX, std.c.SOCK.STREAM, 0, &pair));
        defer _ = std.c.close(pair[1]);
        var connections = [_]Connection{.{ .socket = pair[0] }};
        defer connections[0].close();
        var pool = Pool{ .host = &.{}, .port = 1, .bundle = null, .tls_later = false, .connect_timeout_milliseconds = 1, .acquire_timeout_milliseconds = 60_000, .connections = &connections };
        pools[0] = &pool;
        defer pools[0] = null;
        defer pool.waiters.deinit(std.heap.smp_allocator);
        const original = try beginLease(&pool, 0, &connections[0]);
        const target = try fiber.Fiber.create();
        defer target.destroy();
        var probe = Probe{ .release_on_beat = if (release == Release.during_beat) original else null };
        const now = try tcp.monotonicNanoseconds();
        const interval = @min(now, 10 * std.time.ns_per_s);
        probe.guard = .{
            .context = &probe,
            .client_socket = pair[1],
            .client = .{ .context = &probe, .arm = Probe.arm, .disarm = Probe.noop, .restore = Probe.noop },
            .beat = Probe.beat,
            .end = Probe.noop,
            .keep_alive_nanoseconds = interval,
            .last_write_at = if (release == Release.before_beat) now else now - interval,
        };
        target.prepare(Probe.run, &probe);
        fiber.resumeFiber(target);
        try waits.addWaiting(target);
        const next = try fiber.Fiber.create();
        defer next.destroy();
        next.wait_serial = 1;
        try pool.waiters.append(std.heap.smp_allocator, .{ .target = next, .serial = next.wait_serial });

        if (release != Release.before_beat) {
            const initial_serial = target.wait_serial;
            try waits.collectExpired(try tcp.monotonicNanoseconds(), &ready, std.testing.allocator);
            try std.testing.expectEqual(@as(usize, 1), ready.items.len);
            fiber.resumeFiber(ready.pop().?);
            try std.testing.expectEqual(@as(usize, 1), probe.beats);
            if (release != Release.during_beat) {
                try std.testing.expect(!target.finished);
                if (release == Release.before_registration) hostedTcpRelease(original);
                try waits.addWaiting(target);
                if (release == Release.after_registration) {
                    waits.wake(target, initial_serial);
                    try waits.collectExpired(try tcp.monotonicNanoseconds(), &ready, std.testing.allocator);
                    try std.testing.expectEqual(@as(usize, 0), ready.items.len);
                }
            }
        }
        switch (release) {
            Release.before_beat, Release.after_registration, Release.then_cancel => hostedTcpRelease(original),
            Release.before_registration, Release.during_beat => {},
        }
        if (release != Release.during_beat) {
            try waits.collectExpired(try tcp.monotonicNanoseconds(), &ready, std.testing.allocator);
            try std.testing.expectEqual(@as(usize, 1), ready.items.len);
            if (release == Release.then_cancel) fiber_wait.wakeStopped(target, target.wait_serial, fiber.Stop.client_gone);
            fiber.resumeFiber(ready.pop().?);
        }
        try std.testing.expectEqual(@as(usize, 1), pool.waiters.items.len);
        try std.testing.expect(pool.waiters.items[0].target == next);
        if (release == Release.then_cancel) {
            try std.testing.expect(target.cancelled);
            try std.testing.expectEqual(next.wait_serial, next.woken_serial);
        } else {
            try std.testing.expect(target.finished and probe.acquired_ok);
            try std.testing.expectEqual(@as(u64, 0), next.woken_serial);
        }
    }
}
