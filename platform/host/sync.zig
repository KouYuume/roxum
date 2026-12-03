const std = @import("std");
const builtin = @import("builtin");

// Thin pthread wrappers. The host avoids std.Io synchronization so that the
// Zig std rework (R10) does not reach the connection hand-off path.

pub const Mutex = struct {
    inner: std.c.pthread_mutex_t = std.c.PTHREAD_MUTEX_INITIALIZER,

    pub fn lock(self: *Mutex) void {
        std.debug.assert(std.c.pthread_mutex_lock(&self.inner) == std.c.E.SUCCESS);
    }

    pub fn unlock(self: *Mutex) void {
        std.debug.assert(std.c.pthread_mutex_unlock(&self.inner) == std.c.E.SUCCESS);
    }

    /// Takes the lock when no one holds it; false otherwise.
    pub fn tryLock(self: *Mutex) bool {
        return std.c.pthread_mutex_trylock(&self.inner) == std.c.E.SUCCESS;
    }
};

/// A lock for short sections that rarely wait, such as a connection's
/// state or a job queue. Taking and releasing it without contention is one
/// atomic operation each, where `Mutex` calls into the C library; a thread
/// that must wait spins briefly, then sleeps in the kernel. It cannot be used
/// with `Condition`.
pub const Lock = switch (builtin.os.tag) {
    std.Target.Os.Tag.linux => FutexLock,
    std.Target.Os.Tag.macos => UnfairLock,
    else => @compileError("unsupported operating system"),
};

const FutexLock = struct {
    const free: u32 = 0;
    const taken: u32 = 1;
    /// Taken, and a thread may be sleeping on it: releasing wakes one.
    const waited: u32 = 2;
    const spins = 64;

    state: std.atomic.Value(u32) = std.atomic.Value(u32).init(free),

    pub fn lock(self: *FutexLock) void {
        if (self.state.cmpxchgStrong(free, taken, std.builtin.AtomicOrder.acquire, std.builtin.AtomicOrder.monotonic) == null) return;
        self.lockSlow();
    }

    fn lockSlow(self: *FutexLock) void {
        for (0..spins) |_| {
            std.atomic.spinLoopHint();
            if (self.state.load(std.builtin.AtomicOrder.monotonic) == free and
                self.state.cmpxchgStrong(free, taken, std.builtin.AtomicOrder.acquire, std.builtin.AtomicOrder.monotonic) == null) return;
        }
        // From here the lock is marked waited until it is free, so the
        // releasing thread wakes a sleeper.
        while (self.state.swap(waited, std.builtin.AtomicOrder.acquire) != free) {
            _ = std.os.linux.futex_4arg(&self.state.raw, .{ .cmd = std.os.linux.FUTEX_COMMAND.WAIT, .private = true }, waited, null);
        }
    }

    pub fn unlock(self: *FutexLock) void {
        if (self.state.swap(free, std.builtin.AtomicOrder.release) == waited) {
            _ = std.os.linux.futex_3arg(&self.state.raw, .{ .cmd = std.os.linux.FUTEX_COMMAND.WAKE, .private = true }, 1);
        }
    }

    /// Takes the lock when no one holds it; false otherwise.
    pub fn tryLock(self: *FutexLock) bool {
        return self.state.cmpxchgStrong(free, taken, std.builtin.AtomicOrder.acquire, std.builtin.AtomicOrder.monotonic) == null;
    }
};

const UnfairLock = struct {
    inner: std.c.os_unfair_lock = .{},

    pub fn lock(self: *UnfairLock) void {
        std.c.os_unfair_lock_lock(&self.inner);
    }

    pub fn unlock(self: *UnfairLock) void {
        std.c.os_unfair_lock_unlock(&self.inner);
    }

    /// Takes the lock when no one holds it; false otherwise.
    pub fn tryLock(self: *UnfairLock) bool {
        return std.c.os_unfair_lock_trylock(&self.inner);
    }
};

pub const Condition = struct {
    inner: std.c.pthread_cond_t = .{},

    /// Waits with `mutex` held; spurious wakeups are possible.
    pub fn wait(self: *Condition, mutex: *Mutex) void {
        std.debug.assert(std.c.pthread_cond_wait(&self.inner, &mutex.inner) == std.c.E.SUCCESS);
    }

    pub fn signal(self: *Condition) void {
        std.debug.assert(std.c.pthread_cond_signal(&self.inner) == std.c.E.SUCCESS);
    }
};

test "condition hands a value to another thread" {
    const Shared = struct {
        mutex: Mutex = .{},
        condition: Condition = .{},
        value: ?u32 = null,

        fn produce(self: *@This()) void {
            self.mutex.lock();
            defer self.mutex.unlock();
            self.value = 42;
            self.condition.signal();
        }
    };

    var shared = Shared{};
    const thread = try std.Thread.spawn(.{}, Shared.produce, .{&shared});
    defer thread.join();

    shared.mutex.lock();
    defer shared.mutex.unlock();
    while (shared.value == null) shared.condition.wait(&shared.mutex);
    try std.testing.expectEqual(@as(?u32, 42), shared.value);
}

test "a lock admits one thread at a time" {
    const Shared = struct {
        lock: Lock = .{},
        count: usize = 0,

        fn add(self: *@This()) void {
            for (0..20_000) |_| {
                self.lock.lock();
                defer self.lock.unlock();
                // A read and a separate write: interleaving threads would
                // lose increments.
                const seen = self.count;
                std.atomic.spinLoopHint();
                self.count = seen + 1;
            }
        }
    };
    var shared = Shared{};
    var threads: [4]std.Thread = undefined;
    for (&threads) |*thread| thread.* = try std.Thread.spawn(.{}, Shared.add, .{&shared});
    for (threads) |thread| thread.join();
    try std.testing.expectEqual(@as(usize, 80_000), shared.count);
}

test "try lock fails while the lock is held and succeeds after" {
    var lock = Lock{};
    try std.testing.expect(lock.tryLock());
    try std.testing.expect(!lock.tryLock());
    lock.unlock();
    lock.lock();
    try std.testing.expect(!lock.tryLock());
    lock.unlock();
    try std.testing.expect(lock.tryLock());
    lock.unlock();
}
