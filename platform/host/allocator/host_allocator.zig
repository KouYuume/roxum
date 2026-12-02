//! Routes Roc allocations to persistent or request backing allocators.

const std = @import("std");
const Meta = @import("meta.zig").Meta;
const DecodeHeap = @import("decode_heap.zig").DecodeHeap;
const Prefix = @import("prefix.zig").Prefix;
const RequestHeap = @import("request_heap.zig").RequestHeap;

pub const Domain = @import("domain.zig").Domain;
pub const max_generation = Meta.max_generation;

pub const AllocationMetadata = struct {
    domain: Domain,
    generation: usize,
};

pub fn allocationMetadata(
    pointer: *const anyopaque,
) AllocationMetadata {
    if (decodeOwner(pointer)) |owner| return .{ .domain = Domain.request, .generation = owner.generation };
    const meta = Prefix.storedMeta(pointer);
    return .{
        .domain = Meta.domainOf(meta),
        .generation = Meta.generationOf(meta),
    };
}

fn decodeOwner(ptr: *const anyopaque) ?*DecodeHeap {
    if (!Prefix.isDecoded(ptr)) return null;
    return @ptrFromInt(Prefix.storedMeta(ptr));
}

pub const HostAllocator = struct {
    persistent_allocator: std.mem.Allocator,
    request_allocator: std.mem.Allocator,
    /// The heap behind `request_allocator` when it is a `RequestHeap`. Request
    /// values are allocated and freed in it by direct calls, which the
    /// compiler can inline, instead of through the allocator interface.
    request_heap: ?*RequestHeap = null,

    pub fn alloc(
        self: *HostAllocator,
        domain: Domain,
        generation: usize,
        length: usize,
        alignment: usize,
    ) ?*anyopaque {
        const meta = Meta.pack(domain, generation);
        if (domain == Domain.request) if (self.request_heap) |heap| return allocate(heap, meta, 0, length, alignment);
        return allocate(self.allocatorFor(domain), meta, 0, length, alignment);
    }

    pub fn allocDecoded(owner: *DecodeHeap, length: usize, alignment: usize) ?*anyopaque {
        return allocate(owner.allocator(), @intFromPtr(owner), Prefix.decoder_flag, length, alignment);
    }

    /// `backing` is a `std.mem.Allocator` or a `*RequestHeap`.
    fn allocate(backing: anytype, meta: usize, flag: usize, length: usize, alignment: usize) ?*anyopaque {
        if (!isValidAlignment(alignment)) return null;

        const total_size = checkedTotalSize(
            length,
            alignment,
        ) orelse return null;

        const base = backing.rawAlloc(
            total_size,
            Prefix.backingAlignment(alignment),
            @returnAddress(),
        ) orelse return null;

        return Prefix.write(
            base,
            alignment,
            total_size | flag,
            meta,
        );
    }

    pub fn dealloc(
        self: *HostAllocator,
        ptr: *anyopaque,
        alignment: usize,
    ) void {
        self.deallocChecked(ptr, alignment, null);
    }

    /// Frees `ptr`. With `live_generation`, first stops unless a request
    /// value was allocated in that generation, reading the prefix once for
    /// both (ReleaseSafe keeps the assertion).
    pub fn deallocChecked(
        self: *HostAllocator,
        ptr: *anyopaque,
        alignment: usize,
        live_generation: ?usize,
    ) void {
        std.debug.assert(isValidAlignment(alignment));

        const meta = Prefix.storedMeta(ptr);
        const owner = decodeOwner(ptr);
        if (live_generation) |generation| {
            const allocated_in = if (owner) |message| message.generation else Meta.generationOf(meta);
            const domain = if (owner != null) Domain.request else Meta.domainOf(meta);
            std.debug.assert(domain != Domain.request or allocated_in == generation);
        }
        const total_size = Prefix.storedTotalSize(ptr);
        const bytes = Prefix.basePtr(ptr, alignment)[0..total_size];
        const backing_alignment = Prefix.backingAlignment(alignment);

        if (owner) |message| {
            message.allocator().rawFree(bytes, backing_alignment, @returnAddress());
            message.releaseIfEmpty();
            return;
        }
        const domain = Meta.domainOf(meta);
        if (domain == Domain.request) if (self.request_heap) |heap| return heap.rawFree(bytes, backing_alignment, @returnAddress());
        self.allocatorFor(domain).rawFree(bytes, backing_alignment, @returnAddress());
    }

    pub fn realloc(
        self: *HostAllocator,
        ptr: *anyopaque,
        new_length: usize,
        alignment: usize,
    ) ?*anyopaque {
        if (!isValidAlignment(alignment)) return null;

        const new_total_size = checkedTotalSize(
            new_length,
            alignment,
        ) orelse return null;

        const old_meta = Prefix.storedMeta(ptr);
        const owner = decodeOwner(ptr);
        const size_word = if (owner != null) new_total_size | Prefix.decoder_flag else new_total_size;
        const old_total_size = Prefix.storedTotalSize(ptr);
        const old_base = Prefix.basePtr(ptr, alignment);
        const backing = if (owner) |message| message.allocator() else self.allocatorFor(Meta.domainOf(old_meta));

        // Growing or shrinking in place keeps the data where it is; only the
        // stored size changes.
        if (backing.rawResize(
            old_base[0..old_total_size],
            Prefix.backingAlignment(alignment),
            new_total_size,
            @returnAddress(),
        )) {
            return Prefix.write(old_base, alignment, size_word, old_meta);
        }

        const new_base = backing.rawAlloc(
            new_total_size,
            Prefix.backingAlignment(alignment),
            @returnAddress(),
        ) orelse return null;

        const copy_size = @min(
            old_total_size,
            new_total_size,
        );
        @memcpy(
            new_base[0..copy_size],
            old_base[0..copy_size],
        );

        const new_ptr = Prefix.write(
            new_base,
            alignment,
            size_word,
            old_meta,
        );

        backing.rawFree(
            old_base[0..old_total_size],
            Prefix.backingAlignment(alignment),
            @returnAddress(),
        );

        return new_ptr;
    }

    fn checkedTotalSize(
        length: usize,
        alignment: usize,
    ) ?usize {
        const prefix_length = Prefix.byteLength(alignment);
        if (prefix_length >= Prefix.decoder_flag or length >= Prefix.decoder_flag - prefix_length) return null;
        return prefix_length + length;
    }

    fn isValidAlignment(alignment: usize) bool {
        return alignment != 0 and
            std.math.isPowerOfTwo(alignment);
    }

    fn allocatorFor(
        self: *const HostAllocator,
        domain: Domain,
    ) std.mem.Allocator {
        return switch (domain) {
            Domain.persistent => self.persistent_allocator,
            Domain.request => self.request_allocator,
        };
    }
};

test "isValidAlignment enforces positive powers of two" {
    try std.testing.expect(
        !HostAllocator.isValidAlignment(0),
    );
    try std.testing.expect(
        HostAllocator.isValidAlignment(1),
    );
    try std.testing.expect(
        HostAllocator.isValidAlignment(2),
    );
    try std.testing.expect(
        !HostAllocator.isValidAlignment(3),
    );
    try std.testing.expect(
        HostAllocator.isValidAlignment(4),
    );
}

test "checkedTotalSize handles length and overflow boundaries" {
    const alignment: usize = 16;
    const prefix = Prefix.byteLength(alignment);
    const max_size = Prefix.decoder_flag - 1;
    const max_length = max_size - prefix;

    try std.testing.expectEqual(
        @as(?usize, prefix),
        HostAllocator.checkedTotalSize(0, alignment),
    );
    try std.testing.expectEqual(
        @as(?usize, max_size - 1),
        HostAllocator.checkedTotalSize(max_length - 1, alignment),
    );
    try std.testing.expectEqual(
        @as(?usize, max_size),
        HostAllocator.checkedTotalSize(max_length, alignment),
    );
    try std.testing.expectEqual(
        @as(?usize, null),
        HostAllocator.checkedTotalSize(max_length + 1, alignment),
    );
}

test "HostAllocator alloc and realloc preserve request metadata" {
    var host = HostAllocator{
        .persistent_allocator = std.testing.allocator,
        .request_allocator = std.testing.allocator,
    };

    const old_length: usize = 24;
    const new_length: usize = old_length + 1;
    const alignment: usize = 16;

    const old_ptr = host.alloc(
        Domain.request,
        7,
        old_length,
        alignment,
    ) orelse return error.OutOfMemory;

    const old_meta = Prefix.storedMeta(old_ptr);

    try std.testing.expectEqual(
        Domain.request,
        Meta.domainOf(old_meta),
    );
    try std.testing.expectEqual(
        @as(usize, 7),
        Meta.generationOf(old_meta),
    );

    const new_ptr = host.realloc(
        old_ptr,
        new_length,
        alignment,
    ) orelse {
        host.dealloc(old_ptr, alignment);
        return error.OutOfMemory;
    };
    defer host.dealloc(new_ptr, alignment);

    try std.testing.expectEqual(
        Prefix.byteLength(alignment) + new_length,
        Prefix.storedTotalSize(new_ptr),
    );

    const new_meta = Prefix.storedMeta(new_ptr);

    try std.testing.expectEqual(
        Domain.request,
        Meta.domainOf(new_meta),
    );
    try std.testing.expectEqual(
        @as(usize, 7),
        Meta.generationOf(new_meta),
    );
}
