//! `Compression`: gzip-compresses a response body, and
//! decompresses the HTTP client's, on a blocking-work thread, so a large
//! body does not hold a Roc thread.
const std = @import("std");
const abi = @import("../roc_platform_abi.zig");
const allocator_context = @import("../allocator/context.zig");
const blocking = @import("../blocking.zig");
const fiber_wait = @import("../fiber_wait.zig");
const gzip = @import("../gzip.zig");
const request_bridge = @import("../bridge/request.zig");
const runtime = @import("../runtime.zig");

const CompressJob = struct {
    job: blocking.Job = .{ .run = run },
    input: []const u8,
    result: gzip.Error![]u8 = error.CompressFailed,

    fn run(job: *blocking.Job) void {
        const self: *CompressJob = @fieldParentPtr("job", job);
        self.result = gzip.compressAll(std.heap.smp_allocator, self.input);
    }
};

/// `bytes` gzip-compressed; empty when they could not be (a gzip stream
/// never is).
pub fn hostedCompressGzip(bytes: abi.RocListWith(u8, false)) callconv(std.builtin.CallingConvention.c) abi.RocListWith(u8, false) {
    var compress = CompressJob{ .input = bytes.items() };
    blocking.run(&compress.job);
    var roc_host = rocHost();
    bytes.decref(&roc_host);
    defer fiber_wait.stopIfStreamEnds();
    const compressed = compress.result catch return abi.RocListWith(u8, false).empty();
    defer std.heap.smp_allocator.free(compressed);
    return request_bridge.rocByteListFromSliceChecked(
        compressed,
        .{ .roc_host = &roc_host, .try_alloc = runtime.tryAllocWithHost },
    ) catch abi.RocListWith(u8, false).empty();
}

const DecompressJob = struct {
    job: blocking.Job = .{ .run = run },
    coding: gzip.Coding,
    input: []const u8,
    limit: usize,
    result: gzip.DecompressError![]u8 = error.Invalid,

    fn run(job: *blocking.Job) void {
        const self: *DecompressJob = @fieldParentPtr("job", job);
        self.result = gzip.decompressBounded(std.heap.smp_allocator, self.coding, self.input, self.limit);
    }
};

/// `bytes` decompressed with `coding` (0 gzip, 1 Zstandard), at most
/// `maximum_bytes` of them.
pub fn hostedCompressDecompress(bytes: abi.RocListWith(u8, false), coding: u8, maximum_bytes: u64) callconv(std.builtin.CallingConvention.c) abi.HostCompressDecompressed {
    var decompress = DecompressJob{
        .coding = if (coding == 1) gzip.Coding.zstd else gzip.Coding.gzip,
        .input = bytes.items(),
        .limit = std.math.cast(usize, maximum_bytes) orelse std.math.maxInt(usize),
    };
    blocking.run(&decompress.job);
    var roc_host = rocHost();
    bytes.decref(&roc_host);
    defer fiber_wait.stopIfStreamEnds();
    const decompressed = decompress.result catch |err| return decompressedTag(switch (err) {
        error.TooLarge => abi.HostCompressDecompressedTag.TooLarge,
        error.Invalid, error.OutOfMemory => abi.HostCompressDecompressedTag.Invalid,
    });
    defer std.heap.smp_allocator.free(decompressed);
    const list = request_bridge.rocByteListFromSliceChecked(
        decompressed,
        .{ .roc_host = &roc_host, .try_alloc = runtime.tryAllocWithHost },
    ) catch return decompressedTag(abi.HostCompressDecompressedTag.Invalid);
    var result: abi.HostCompressDecompressed = undefined;
    result.payload = std.mem.zeroes(@TypeOf(result.payload));
    result.tag = abi.HostCompressDecompressedTag.Decompressed;
    const payload: *abi.RocListWith(u8, false) = @ptrCast(@alignCast(&result.payload));
    payload.* = list;
    return result;
}

fn decompressedTag(tag: abi.HostCompressDecompressedTag) abi.HostCompressDecompressed {
    var result: abi.HostCompressDecompressed = undefined;
    result.payload = std.mem.zeroes(@TypeOf(result.payload));
    result.tag = tag;
    return result;
}

fn rocHost() abi.RocHost {
    const context = allocator_context.current() orelse @panic("allocator context is not set");
    return runtime.makeRocHost(@ptrCast(context.host_allocator));
}

test "cancelling compression and decompression releases the persistent input" {
    const allocator = @import("../allocator/host_allocator.zig");
    const fiber = @import("../fiber.zig");
    const Probe = struct {
        input: []const u8,
        decompress_limit: ?u64,
        memory: allocator.HostAllocator,

        fn start(target: *fiber.Fiber) void {
            const self: *@This() = @ptrCast(@alignCast(target.userdata.?));
            allocator_context.setCurrent(.{ .host_allocator = &self.memory, .domain = allocator.Domain.persistent, .generation = 0 });
            var host = rocHost();
            const bytes = abi.RocListWith(u8, false).fromSlice(self.input, &host);
            allocator_context.clearCurrent();
            allocator_context.setCurrent(.{ .host_allocator = &self.memory, .domain = allocator.Domain.request, .generation = 1 });
            target.stop.store(fiber.Stop.client_gone, std.builtin.AtomicOrder.release);
            if (self.decompress_limit) |limit| {
                _ = hostedCompressDecompress(bytes, 0, limit);
            } else {
                _ = hostedCompressGzip(bytes);
            }
        }
    };

    const plain = "input";
    const encoded = try gzip.compressAll(std.testing.allocator, plain);
    defer std.testing.allocator.free(encoded);
    const Case = struct { input: []const u8, limit: ?u64 };
    for ([_]Case{
        .{ .input = plain, .limit = null },
        .{ .input = encoded, .limit = plain.len },
        .{ .input = encoded, .limit = plain.len - 1 },
        .{ .input = plain, .limit = plain.len },
    }) |case| {
        // Teardown reclaims unreturned results in the request domain.
        var request = std.heap.ArenaAllocator.init(std.testing.allocator);
        defer request.deinit();
        var probe = Probe{ .input = case.input, .decompress_limit = case.limit, .memory = .{
            .persistent_allocator = std.testing.allocator,
            .request_allocator = request.allocator(),
        } };
        const target = try fiber.Fiber.create();
        defer target.destroy();
        target.prepare(Probe.start, &probe);
        fiber.resumeFiber(target);
        try std.testing.expect(target.cancelled);
    }
}
