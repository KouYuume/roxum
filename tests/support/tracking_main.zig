const std = @import("std");
const builtin = @import("builtin");
const host = @import("host");
const tracking_environment = @import("allocator/tracking_environment.zig");

comptime {
    host.exportRuntime();
    if (!builtin.is_test) {
        @export(&cMain, .{ .name = "main" });
    }
}

fn cMain(
    argc: c_int,
    argv: [*][*:0]u8,
) callconv(std.builtin.CallingConvention.c) c_int {
    if (argc < 1) return 2;
    const arguments: []const [*:0]const u8 = @ptrCast(argv[1..@intCast(argc)]);
    const options = host.launch.parse(arguments) orelse return 2;
    host.launch.apply(options);

    if (options.check_init) return runWorker(null, true);
    host.supervisor.run(workerMain, .{}) catch |err| {
        host.diagnostics.hostFailed(err);
        return 1;
    };
}

fn workerMain(port_override: ?u16) c_int {
    return runWorker(port_override, false);
}

fn runWorker(port_override: ?u16, check_init: bool) c_int {
    var environment = tracking_environment.Environment.init(
        std.heap.page_allocator,
    );
    defer environment.deinit();

    const result = if (check_init) host.server.checkInit(&environment) else host.server.run(&environment, .{}, port_override);
    if (check_init and environment.persistent.invalid_frees != 0) {
        host.diagnostics.hostFailed(error.InvalidFree);
        return 2;
    }
    if (check_init and environment.persistent.liveCount() != 0) {
        host.diagnostics.hostFailed(error.PersistentAllocationLeak);
        return 2;
    }
    result catch |err| {
        host.diagnostics.hostFailed(err);
        return 1;
    };
    return 0;
}
