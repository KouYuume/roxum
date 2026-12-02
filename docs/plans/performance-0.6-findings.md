# 0.6 HTTP performance findings · 2026-12-01

The December 2 native candidate reached throughput ratios against axum of 0.790 and 0.856 for routing and dynamic JSON on one core, and 0.943 and 1.020 on two cores. Two-core dynamic JSON passed the throughput target and two-core routing passed the p99 target. The one-core dynamic JSON p99 control lacked precision. The 64 KiB file targets passed on the earlier guarded build. The subsequent user-space changes await native comparison. Current evidence leaves the investigation open. [Native results](../performance.md#06-system-call-and-clock-candidate) · [Release criteria](performance-0.6.md)

## Native comparisons before the December 2 candidate

Each ratio is roxum/axum with its paired 95% interval. The servers used equal budgets of one or two physical cores and 4 GiB on native x86-64 Linux, with a separate load generator. Throughput passes when the lower bound is at least 0.95. Steady-state p99 at a fixed arrival rate passes when the upper bound is at most 1.05. Routing on one core uses the independent saturation repeat that passed the generator and identical-binary controls. [Comparison protocol](../../bench/m13/protocol.md)

| Workload | Cores | Saturation throughput ratio | Steady p99 ratio | Targets met |
|---|---:|---:|---:|---|
| Routing with one capture | 1 | 0.642 [0.636, 0.647] | 1.493 [1.451, 1.537] | Neither |
| Dynamic JSON with middleware | 1 | 0.671 [0.665, 0.678] | 1.417 [1.368, 1.467] | Neither |
| Warm 64 KiB file | 1 | 1.130 [1.120, 1.141] | 0.965 [0.955, 0.975] | Both |
| Routing with one capture | 2 | 0.798 [0.786, 0.810] | 1.016 [0.990, 1.043] | p99 |
| Dynamic JSON with middleware | 2 | 0.853 [0.841, 0.865] | 1.119 [1.099, 1.140] | Neither |
| Warm 64 KiB file | 2 | 1.085 [1.071, 1.098] | 0.904 [0.855, 0.956] | Both |

Absolute rates, latencies, arrival rates and control intervals are recorded for [one-core throughput](../performance.md#one-core-saturation-throughput-with-the-normalization-guard), [one-core p99](../performance.md#one-core-steady-state-latency-at-matched-load), [two-core routing and JSON](../performance.md#06-two-core-pilot) and [file serving](../performance.md#06-file-serving).

## Which optimizations the evidence supports

- **Retained — path normalization.** Checking for a percent sign before converting a path segment to bytes removed three short-lived allocations on the ordinary routing path. Native one-core routing throughput improved 5.7% (95% interval +5.1% to +6.4%). Follow-up routing and dynamic JSON checks met the steady-state p99 and peak-memory regression limits. [Allocation traces](../performance.md#slab-reuse-on-the-routing-path) · [Native timing](../performance.md#routing-comparison-with-the-string-guard) · [Acceptance checks](../performance.md#normalization-guard-decision)
- **Pending — capture decoding and validation.** Skipping decoding for unescaped captures and checking slash-free values directly reduced request-heap slots from 10 to 8 for `42` and from 12 to 11 for `%34%32`. The ordinary route used 5.5% fewer user instructions. All four diagnostic builds passed 35 path checks. Uninstrumented local arm64 Linux runs showed throughput gains of 3.6% [1.9%, 5.4%] and 3.7% [0.6%, 6.8%], respectively. The local p99 controls and small-response memory controls lacked the precision needed for adoption. File serving alone ruled out a 5% increase in sampled process-tree peak RSS. [Build variants, controls and results](../performance.md#where-the-extra-allocations-occur)
- **Request IDs.** The default policy made one 16-byte random syscall per routing request. Switching to a trusted incoming ID changed semantics, and the local routing CPU difference of 0.28 µs/request had a 95% interval of −0.26 to +0.82. This leaves its contribution to the native gap unresolved. [Request ID experiment](../performance.md#request-id-cost-on-the-guarded-build)

## Why the local p99 experiments stopped

On the local arm64 VM, all 72 fixed-rate trials met the offered-rate gates. For ordinary routing, escaped routing and dynamic JSON, about 90% of the duration near corrected p99 elapsed between the load generator emitting a rate token and recording request start. An average of 63.7 of 64 requests were already active during these waits. File serving behaved differently: its median pre-start share was 11.6%. These are client-clock observations; a busy connection can also be waiting for a server response. [Trace decomposition and occupancy](../performance.md#where-the-extra-allocations-occur)

| Ordinary routing control | Observation | Implication |
|---|---|---|
| Double connections, hold 100,066 req/s | Mean occupancy during near-p99 waits rose from 63.6/64 to 127.7/128. The paired p99 ratio was 0.887 [0.613, 1.284]. | Neither pool size resolved ±5% in identical-binary trials. |
| Halve the rate, hold 64 connections | Median steady p99 fell from 4.51 to 1.68 ms. At 50,033 req/s the identical-binary p99 interval was [1.019, 1.401]. | A lower p99 did not restore the precision needed to compare builds. |

Keep the frozen native comparison settings. These controls support pausing local load and pool-size sweeps. The capture optimization still needs a comparison with sufficient p99 and memory precision before adoption. [Native measurement procedure](../../bench/m13/remote.md#fixed-rate-latency-measurements)

## Investigation question and evidence

At matched one-core load, service CPU per response was 8.94 vs 6.04 µs for routing and 9.88 vs 7.00 µs for dynamic JSON (roxum vs axum). The similar excesses of 2.90 and 2.88 µs motivate testing work common to both paths. In one native routing profile, about 3.2 of 3.9 additional sampled CPU seconds were in user space. That profile preceded the retained guard; the remaining gap still needs attribution. [Matched-load CPU](../performance.md#one-core-steady-state-latency-at-matched-load) · [Profile and sampling limits](../performance.md#routing-cpu-profile-at-matched-load)

The [local follow-up](#local-follow-up-on-shared-request-cost) compares fixed-response, routing and dynamic JSON instruction records against the native profile, isolates shared operations and tests their cost per completed request. Deferral on Roc grounds requires a reproducer on the pinned toolchain, a measured contribution to the gap and a numerical condition for resuming work. [Investigation procedure](../../bench/m13/investigation.md) · [Release decision](performance-0.6.md#3-decide-whether-to-release-or-resume-investigation)

The tables above link to the repository measurement record. For auditing this checkout, the following paths under the Git-ignored `reports/` directory locate the underlying evidence:

| Evidence | Local artifacts |
|---|---|
| Native throughput and latency | `{routing-repeat,one-core-saturation,one-core-latency,two-core-pilot,two-core-latency,file-p99}.*/summary.json` and `file-pilot.*/native/raw.json` |
| Capture throughput | `capture-speed.*/protocol.txt`, `provenance.txt`, `rows.json` and `summary.json` in the same directory |
| Fixed-rate traces and occupancy | `capture-followup.*/block-*.json.db.gz` with `summary.json`, `tail-phases.json` and `occupancy.json` |
| Connection-count and load controls | `route-pool.*/results.json` and `route-rate.*/results.json`, each alongside the protocol, binary hashes and trial traces |

## Local follow-up on shared request cost

The archived November instruction profiles cover pre-encoded JSON. Dynamic JSON reads middleware-provided data and serializes it per request, so the historical JSON row cannot supply its instruction count. The December capture profiles cover routing only. A matched three-workload comparison therefore needs fresh local instruction counts. The native CPU profile in `reports/aws-benchmark/dec-profile-*/summary.txt` remains the reference for sampled time; it was taken before the normalization guard.

### Matched instruction counts and host validation

Three Callgrind repetitions ran the current applications on one arm64 Linux vCPU with 64 HTTP/1.1 connections. Each estimate subtracts 2,000-request work from 12,000-request work and divides by 10,000. The axum build used the repository lockfile, Debian rustc 1.85.1 and one Tokio worker. All 45 scenario/build/repetition combinations passed the response checks. The four Roc binaries also passed 15 path contract checks each. Medians below are user-space instructions per request. [Counting method and limitations](../../bench/m13/investigation.md#instruction-counts-per-request)

| Workload | roxum with normalization guard | axum | Pre-split the three known fixture paths | Start trie lookup at split index 1 | Pending capture optimization |
|---|---:|---:|---:|---:|---:|
| Plaintext | 23,564 | 12,589 | 23,222 | 23,508 | 23,558 |
| Routing | 28,499 | 14,154 | 27,868 | 28,462 | 26,763 |
| Dynamic JSON | 34,664 | 21,613 | 34,139 | 34,623 | 32,577 |

The fixed-response path already carries about 11,000 more instructions than axum. Supplying the known path segments saved about 631 instructions on routing and 525 on dynamic JSON; this fixture-specific diagnostic still performs path selection. The general index change saved only 37–41 instructions on those two paths. Neither warrants a production change on this evidence. The pending capture optimization removed appreciably more work on both parameterized routes. Local instruction counts include user-space scheduling and exclude kernel work and stalls; they cannot assign the native CPU-time gap to a particular subsystem.

HTTP/1 admission and the Zig-to-Roc bridge both classify the request head and validate the target. An isolated bridge benchmark compared the current sequence with passing the already-validated head into the same request builder. Both versions allocated the same number of values (two), requested the same bytes, produced the same checksums, and released all live allocations. Six paired process runs, with six samples of 100,000 constructions per case in each process, used the captured oha request headers. Mean paired savings in ns/request were 9.8 [−2.8, 22.4] for plaintext, 33.5 [22.5, 44.6] for routing and 21.1 [9.9, 32.2] for dynamic JSON (95% intervals). This isolates a small local cost. Carrying a validated head through asynchronous admission would also require proving the lifetime of its borrowed slices. [Bridge benchmark](../../bench/request_bridge.zig) · [Request lifetime contract](../design/execution-model.md)

The local artifact set is `reports/shared-cpu.*/`: `ir-{0,1,2}.json` records hashes, tool versions, counts and functions; `wire.json` contains the request fixtures; `bridge-*-{once,twice}.csv` and `initial-summary.json` retain the measurements. Source variants and build scripts are in the same directory.

### Where the native CPU difference remains after the guard

The saved fixed-rate cgroup snapshots separate CPU charged to user and system time on the guarded build. Subtract the before counters from the after counters, divide by completed responses, then pair roxum and axum within each of six blocks. These are mean excess µs per response with paired 95% intervals over the full measured run (startup included). They exclude kernel work charged outside the service cgroup. All 108 original trials passed the response and rate gates.

| Cores and workload | Excess user CPU | Excess system CPU |
|---|---:|---:|
| 1, routing | 2.39 [1.85, 2.93] | 0.51 [0.14, 0.89] |
| 1, dynamic JSON | 2.52 [2.08, 2.96] | 0.37 [−0.23, 0.96] |
| 2, routing | 2.09 [1.87, 2.31] | 0.07 [−0.11, 0.24] |
| 2, dynamic JSON | 1.88 [1.65, 2.11] | 0.03 [−0.15, 0.21] |
| 1, file | −0.18 [−1.93, 1.58] | −4.26 [−6.12, −2.40] |
| 2, file | −3.51 [−5.17, −1.86] | −4.83 [−7.01, −2.64] |

User-space work accounts for most of the CPU difference on the two missed workloads at both budgets. Both Zig host code and generated Roc code run in user space. In the earlier one-core routing profile, 360 of 1,137 user-space samples landed in generated Roc or generated reference-count symbols, 120 in named request-heap symbols and 74 in named HTTP parser symbols. This symbol-name breakdown covers one pre-guard profile and excludes callees from each category. See `shared-cpu.*/native-symbols.json`. The CPU split cannot apportion time between them or explain queueing delay. The analysis and all identical-axum control differences are in `shared-cpu.*/native-cpu.{py,json}`; the inputs are the original `native/*raw.json` files listed above.

### Capture candidate with independent memory accounting

A fresh server cgroup per trial excluded the load generator and observer from the Linux `memory.peak` counter. Six balanced blocks per workload compared the current binary, an identical copy and the capture candidate at the original local fixed rates. The memory allowance was 1 MiB, as in the native normalization-guard experiment. All 54 trials passed response and aggregate rate gates. After reading the fixed-rate peak, the warmed server also handled 300,000 saturation requests.

| Workload | Peak increase, candidate vs baseline (MiB, 95% interval) | Identical-binary peak difference (MiB, 95% interval) | Saturation throughput ratio (95% interval) |
|---|---:|---:|---:|
| Routing | −0.14 [−1.66, 1.38] | −0.44 [−1.68, 0.79] | 1.029 [1.015, 1.044] |
| Escaped routing | +1.35 [0.16, 2.54] | +0.65 [−0.41, 1.70] | 1.011 [0.983, 1.039] |
| Dynamic JSON | −0.02 [−1.52, 1.48] | +0.11 [−0.62, 0.84] | 1.035 [1.001, 1.071] |

Neither routing memory control resolved ±1 MiB. The JSON memory control passed, but the candidate's upper bound exceeded the allowance. Ordinary routing replicated a throughput gain; escaped routing excluded a 5% throughput regression. The JSON throughput control missed ±5% (0.949–1.057). The earlier file-memory result applies only to warmed file serving. Keep the candidate pending. See `shared-cpu.*/isolated-{protocol.txt,summary.json}` and the per-trial records.

### System calls and a host-side lead

Two count-only strace repetitions on the three local workloads found about 4.05 calls/request in roxum and 2.02 in axum. Both issued about one receive and one vectored write. The principal differences were a fresh-ID random read (1.00 vs 0) and an event-poller wait (about 1.00 vs 0.02). The latter can be a nonblocking poll. Counts establish neither time asleep nor the CPU cost of changing scheduling. The native user/system split above and the public ID, timeout and scheduling contracts limit what can be inferred from the syscall totals. See `shared-cpu.*/syscall-summary.json`.

Source-attributed Callgrind runs isolated an identical 1,328 memset instructions/request on all three routes at the line that resets the optional deferred HTTP/2 response head when acquiring a pooled request. Its payload contains header and trailer arrays with 64 entries each. HTTP/1 also paid this cost in the ReleaseSafe build. An isolated Zig variant stores a separate presence flag, sets it only after successful initialization and reads or frees the payload only while present. The generated Roc dispatch wrapper also spans multiple inlined operations; a single wrapper symbol cannot identify a compiler limitation. See `shared-cpu.*/edge-summary.json`, the raw `attr-*/callgrind.*` profiles and the [HTTP/2 deferred response type](../../platform/host/http2/deferred_response.zig).

Three profiling repetitions of each host binary put the ordinary routing median at 28,503 → 27,159 instructions/request with the separate presence flag. Plaintext fell from 23,559 to 22,216 and dynamic JSON from 34,666 to 33,324. In the Linux speed fixture, the variant passed the production HTTP/2 listener checks over TCP and Unix sockets, including bodyless responses, stream output, peer resets and shutdown. The isolated build and diff are retained in `shared-cpu.*/build-host.sh` and `host-after.patch`.

A separate Roc experiment tested repeated inspection of reply wrappers. Reusing just the writer lookup saved 245 instructions/request on routing and 432 on dynamic JSON. Classifying an ordinary buffered reply once, while dispatching file, stream and compressible replies through their existing paths, saved 755 and 1,289, respectively. That variant passed the HTTP/2 listener and file-serving fixtures, including conditional and range requests. See `shared-cpu.*/reply-{0,1,2}.json`, `plain-reply.patch`, `h2-verify.log` and `reply-fixtures.log`.

In uninstrumented local saturation trials, the host change on its own improved ordinary routing throughput by 2.5% [0.4%, 4.7%] and reduced service CPU/request by 2.2% [0.3%, 4.1%]. Plaintext throughput rose 1.0% [0.3%, 1.7%]; dynamic JSON was unresolved at +1.1% [−1.5%, 3.7%]. All three identical-binary throughput controls resolved ±5%. In a separate comparison, classifying plain replies alone gave a routing ratio of 1.020 [0.986, 1.055]. Combining it with capture handling gave 1.046 [1.015, 1.078] versus baseline, with a passing routing control. Plaintext and JSON throughput controls failed that experiment's precision check. The combined comparison does not isolate a speed benefit from reply classification. All 150 trials passed the endpoint and load checks. See `shared-cpu.*/speed-{host,reply}-summary.json`.

### Combined candidate across the release workloads

The final local comparison combined the HTTP/2 head flag, capture short paths and plain buffered reply classification. It compared the combined binary, its freshly built baseline, an identical baseline control and axum in eight balanced blocks per workload. Every measured request passed the status and byte checks; pre/post probes checked actual content, JSON middleware behavior and the full file. The complete matrix contains 96 trials and 16,320,000 measured requests. The first partial file block is preserved separately: axum's file-worker thread membership changed during load, invalidating thread-delta CPU accounting. The complete repeated block and all subsequent file blocks use process-wide CPU ticks. Axum exits on the controller's SIGTERM (−15); roxum drains and exits zero.

| Workload | Combined / baseline throughput (95% interval) | Combined / baseline CPU/request (95% interval) | Identical-binary control outcome |
|---|---:|---:|---|
| Routing | 1.004 [0.990, 1.018] | 0.937 [0.924, 0.949] | Both controls passed |
| Dynamic JSON | 1.051 [0.960, 1.151] | 0.898 [0.829, 0.971] | Both controls missed ±5% |
| File, 64 KiB | 1.028 [0.983, 1.075] | 0.983 [0.951, 1.016] | CPU control passed; throughput control missed ±5% |

On ordinary routing the combined candidate used about 6.3% less CPU per completed response. Throughput was indistinguishable at the precision of this experiment. Median saturation rates were about 155,000 req/s for each of baseline, combined and axum, while median server CPU was 5.89, 5.54 and 4.72 µs/request, respectively. These local rates cannot qualify parity. See `shared-cpu.*/stack-protocol.txt`, `speed-stack-summary.json`, `interrupted-file-block/` and `provenance.json`. All nine diagnostic Roc binaries passed the extended 35 path checks. The combined binary also passed the production HTTP/2 and file fixtures.

### Sensitivity to the load generator

Splitting the same four load vCPUs and 64 connections across two client processes changed routing throughput differently for each server. The table gives paired two-client / one-client throughput ratios and 95% intervals from four alternating pairs per cell. Each of the 48 trials completed 480,000 measured requests and passed the response checks. Rates include client launch and output collection. See `shared-cpu.*/capacity-protocol.txt`, `capacity-summary.json` and the individual trial JSON files.

| Workload | Guarded baseline | Combined candidate | axum |
|---|---:|---:|---:|
| Routing | 1.010 [1.003, 1.017] | 1.071 [1.064, 1.079] | 1.413 [1.374, 1.453] |
| Dynamic JSON | 0.942 [0.936, 0.947] | 0.991 [0.961, 1.021] | 1.030 [0.996, 1.065] |

With two clients, median routing throughput reached 155,123 req/s on the baseline, 163,956 on the candidate and 216,358 on axum. The convergence near 155,000 with one client therefore cannot establish parity. For dynamic JSON, the split slowed the baseline, stayed within ±5% for the candidate and left the axum result unresolved against that margin. These measurements establish sensitivity to client configuration. They do not establish spare generator capacity on the shared VM.

## December 2 follow-up: per-request system calls and clock reads

The earlier sections left the two extra system calls per request unattributed in time. Removing them, with the three pending candidates applied, changed the local result more than any user-space change so far. The local results below preceded the [native comparison](../performance.md#06-system-call-and-clock-candidate), which decides against the release targets.

| Change | What it removes per request | Where |
|---|---|---|
| Random bytes for generated request IDs are read 256 at a time | 15 of 16 `getrandom` calls. Every ID still comes from kernel random bytes used once; a forked child starts with an empty pool | `platform/host/request_id.zig` |
| A Roc thread with jobs of its own waiting looks at the poller once per millisecond or 64 jobs | About one zero-timeout `epoll_wait` and two clock reads. A thread whose queue is empty still polls before each job | `platform/host/server.zig`, [scheduling](../design/execution-model.md#scheduling-and-connection-ownership) |
| One clock read serves the queue timeout and the request start; one serves the write deadline and the `Date` header, whose wall-clock second is read once per second | Three clock reads | `platform/host/server.zig`, `platform/host/connection.zig` |
| Deferred HTTP/2 head flag, capture short paths, plain buffered reply classification | The work measured in the sections above | `platform/host/server.zig`, `platform/Router.roc`, `platform/Reply.roc`, `platform/main.roc` |

Count-only strace over 20,000 routing requests on the local arm64 Linux VM gave 4.06 calls/request before (receive, vectored write, `getrandom`, `epoll_pwait` at about 1.00 each) and 2.15 after (`getrandom` 0.06, `epoll_pwait` 0.03). axum made 2.06.

Six balanced blocks compared the tree before these changes (normalization guard only), the tree with all of them, and axum, with 300,000 measured requests per trial. Ratios are paired with 95% intervals; CPU is server user plus system time per response.

| Workload | Before, req/s | After, req/s | axum, req/s | After / before throughput | After / before CPU per response | After user + system µs | axum user + system µs |
|---|---:|---:|---:|---:|---:|---:|---:|
| Plaintext | 171,774 | 214,548 | 240,497 | 1.246 [1.236, 1.256] | 0.794 [0.788, 0.800] | 2.73 + 1.77 | 2.28 + 1.75 |
| Routing | 156,568 | 194,980 | 220,968 | 1.245 [1.235, 1.255] | 0.797 [0.790, 0.804] | 3.13 + 1.82 | 2.67 + 1.72 |
| Dynamic JSON | 141,065 | 173,704 | 158,102 | 1.231 [1.211, 1.252] | 0.808 [0.791, 0.826] | 3.55 + 2.03 | 4.10 + 2.02 |

User-space instructions per request fell from 24,215 to 21,852 (plaintext), 29,323 to 25,218 (routing) and 35,687 to 30,499 (dynamic JSON); axum measured 13,018, 14,828 and 22,698 in the same container. System time per response is now close to axum's on all three workloads.

The changed tree passed `zig build test`, the 15 path contracts, and the complete Linux arm64 check suite (662 jobs). On macOS the suite passed except three gRPC checks, where the local `protoc` binary was killed at startup before any roxum code ran.

These are local saturation diagnostics on a shared VM with the server pinned to one vCPU and two load processes; they cannot qualify parity, and fixed-rate p99 and peak memory were not measured. The poller change alters when a busy thread notices readiness, so its effect on tail latency at matched load is the first thing to check natively.

A diagnostic host built with `-Dhost-optimize=ReleaseFast` used 14% fewer instructions per routing request than the same sources in ReleaseSafe (21,816 vs 25,316) and gave a local throughput ratio of 1.061 [1.059, 1.062]. The release host stays ReleaseSafe; this measures what the safety checks cost on this path, not a proposed change.

After these changes, the remaining local difference from axum on routing is user-space work: the instruction profile is flat, with no single item above about 7% of a request. The largest groups are generated Roc code and reference counting (about 6,100 instructions), HTTP/1 parsing (5,550), and the allocation layers (3,560).

## December 2 follow-up: user-space work per request

After the native comparison, the remaining CPU difference was user time. These changes reduce it without changing behavior or the release build mode:

| Change | Where |
|---|---|
| A header line that is whole in the input is checked first and then taken in one step, calling the framing tracker in the same order as the per-byte states. A line that is incomplete or unusual is left to those states unchanged. | `platform/host/http1/parser.zig` |
| Host port digits are taken as a run, like the host name before them. | `platform/host/http1/authority.zig`, `framing.zig` |
| Token and field-value runs check 16-byte blocks; token blocks of letters, digits and `-` are checked at once and other bytes go to the table. | `platform/host/http1/syntax.zig` |
| The event loop hands its finished parser to the connection instead of copying it into a new allocation, and the Roc thread returns it for the next head. | `platform/host/event_loop.zig`, `server.zig` |
| The bridge selects method candidates by length and validates the path in one pass; the debug label copies visible-ASCII blocks of 16 bytes at once. | `platform/host/bridge/request.zig`, `request_debug.zig` |

A local parser benchmark on the oha routing head (136 bytes, four headers) went from 311 to 215 ns per parse in ReleaseSafe; ReleaseFast was 298 ns before the change, so the cost was the per-state work rather than safety checks. A test feeds 33 valid and invalid heads both whole and one byte at a time and requires the same result, errors included; token and field-value runs and copies are checked against the per-byte classes for every byte value around the block boundaries.

User-space instructions per request in the local Callgrind container, measured in one run with axum:

| Workload | Before | After | axum |
|---|---:|---:|---:|
| Plaintext | 24,432 | 21,585 | 13,000 |
| Routing | 27,129 | 24,344 | 14,981 |
| Dynamic JSON | 32,936 | 30,227 | 22,696 |

The scheduling-and-locks row includes the event loop's timer tick, which Callgrind inflates in proportion to elapsed time and which varies between runs. Excluding that row, routing fell from 22,034 to 19,250 (−12.6%), plaintext from 18,873 to 16,441 and dynamic JSON from 27,196 to 24,249. HTTP/1 parsing fell from 5,552 to 3,598 on routing. Validating response header names and values in padded 16-byte blocks added instructions for these short fields and was not kept.

The local VM was too loaded to time these changes, so no throughput result is claimed. Both full check suites passed on the changed tree (macOS 666 jobs, Linux arm64 663 jobs).

### What remains

Per routing request, roxum still runs about 9,000 more user-space instructions than axum. The largest groups:

| Group | roxum | Notes |
|---|---:|---|
| Roc code, including reference counting | 6,100 | About 4,500 on plaintext: request head records, the pipeline, response conversion, path splitting into a list, and reference counts on shared request fields |
| HTTP/1 parsing | 3,600 | axum's parsing and header map together take about 2,000 |
| Allocation | 3,500 | Eight allocations of about 450 instructions per allocate/free pair through five layers; axum spends about the same in glibc for its allocations |
| Scheduling, excluding the timer tick | 2,900 | Event loop dispatch and completion, fiber switch, own-queue push and pop, connection locks and admission atomics; axum 1,270 |
| Bridge, connection and response encoding | 3,000 | Header list construction with lowercase names, head screening, response header validation |

## December 2 follow-up: request path, reply and allocation layers

These changes continue the user-space work above. The working notes describe 556, 394, 950 and 372 as reductions in total instructions per request after subtracting timer-tick work. The original profiles and comparison builds for these four estimates are unavailable. Their baselines and subtraction cannot be verified. Do not sum them or use them to attribute the measured aggregate change.

| Change | Reduction | Where |
|---|---|---|
| The router matches the path one segment at a time from the text, instead of splitting it into a list first. A catch-all captures the rest of the path as it is. | Routing about 556 | `platform/Router.roc` |
| Headers the host builds itself (framing, `Date`, debug fields) are copied without validating them again; application headers are still validated. Debug builds check both. | About 394 | `platform/host/http1/encoder.zig`, `connection.zig` |
| The router returns the route name beside the reply instead of wrapping the reply in a route mark. `Reply.with_route` and `Reply.route` are removed; `Pipeline` reports whether the reply came from inside the route's layers, so an `AfterHandler` stage that replaces the reply no longer drops the route name (see the changelog). A reply without streaming, file or compression wrappers takes a shorter path to the host. | About 950 | `platform/Router.roc`, `Pipeline.roc`, `Reply.roc`, `main.roc` |
| The bridge builds the request from the method and target that admission already validated, instead of parsing the head again. | About 372, with the remaining HTTP/1 parsing changes | `platform/host/bridge/request.zig`, `http1/parser.zig` |
| The response write reads the monotonic clock once for the connection's next deadline and the `Date` header. | Not visible in instruction counts; aimed at clock-read time | `platform/host/event_loop.zig`, `connection.zig` |
| Connection, job-queue and request-ID pool locks take one atomic operation without contention (a futex lock on Linux, `os_unfair_lock` on macOS) instead of a C library mutex. | Not resolved; see below | `platform/host/sync.zig` |
| Request values are allocated and freed in the request heap by direct calls instead of through the allocator interface, and a free reads the allocation prefix once for the generation check and the free. | Plaintext about 160, routing about 240 | `platform/host/allocator/host_allocator.zig`, `runtime.zig` |
| An emptied slab stays laid out as its size class's spare, one per class, counted against the cache limit, instead of returning its page to the page cache. | Routing 35–42 in the non-scheduling subtotal across the recorded lock and spare-slab builds | `platform/host/allocator/request_heap.zig` |

Three attempts were not kept: a per-thread request slot, which did not reduce the count; a flat `Reply` representation, which increased it; and changes to the public `HeaderName` and `HeaderValue` types, whose gain was small. Finding the allocation context from `RocHost.env` instead of the stack pointer was not attempted: generated Roc code calls the exported `roc_alloc` and `roc_dealloc`, which receive no host pointer, so it would bypass few calls.

The lock change could not be resolved by instruction counts. Two runs each of the tree with the new lock and of the same tree with `Lock` aliased to the mutex differed by less than the variation between runs of one binary (up to about 800 instructions, from the timer tick). In the mutex build Callgrind attributed the event loop's code to `pthread_mutex_unlock`, so function rows cannot be compared either. Routing totals were 19,813 and 20,648 with the lock and 19,844 and 19,864 with the mutex. The direction is unresolved. The next native experiment tests the combined candidate. Independent lock adoption would require a contention comparison including CPU cost and waiting time on the relevant OS. See `reports/dec2-{lock,mutex}-instr-*.json`.

After all of the changes, two runs gave the following counts (`reports/dec2-ab-instr-*.json`):

| Workload | Excluding scheduling and locks | Total | Roc code | HTTP/1 parsing | Allocation | Bridge |
|---|---:|---:|---:|---:|---:|---:|
| Plaintext | 13,988 / 13,979 | 16,455 / 16,453 | 4,064 | 3,057 | 1,735 | 1,648 |
| Routing | 16,690 / 16,680 | 19,294 / 19,271 | 5,711 | 3,080 | 2,376 | 1,691 |

Rows other than scheduling and locks agreed within 30 instructions between runs. None of these changes has been timed: the local VM cannot qualify throughput, and the native measurement is still to be scheduled. On the changed tree the Linux arm64 suite passed all 663 jobs. The macOS suite passed 664 of 665; the remaining job failed only because the integration manifest's platform source digest had not been refreshed, and passed after the refresh. Earlier Linux listen-options failures at 255 or 256 threads included an exit before port publication and a shutdown timeout. The cause is unresolved. Three standalone passes and a subsequent full pass establish intermittency. On December 3 a Linux arm64 container pinned to four vCPUs ran four CPU burners. Six blocks alternated the candidate and the same sources with `Lock = Mutex` for dev and speed builds at 255 and 256 threads. All 48 startup, HTTP and shutdown checks passed (24 per lock). CPU load alone did not reproduce either failure in this run. The suite runs this high-thread-count test in its exclusive lane. Failure reports retain the configured count and server stderr.

## Where to resume

Use the December 2 candidate as the immediate baseline. With axum held fixed, reaching a throughput point ratio of 0.95 requires another 20.3% on one-core routing, 11.0% on one-core dynamic JSON and 0.7% on two-core routing. Two-core dynamic JSON already passed the throughput target. The release decision uses the paired confidence bounds. Two-core routing memory and two-core dynamic JSON p99 against the December 2 baseline remain unresolved. One-core dynamic JSON p99 against axum also lacked control precision.

The [next native experiment](../../bench/m13/remote.md#combined-user-space-candidate) compares both roxum builds at saturation and at fixed load. A passing aggregate result leaves the independent contributions of the lock and spare slab open. File serving needs a separate regression check on hosts with network headroom. The [public API changes](../../CHANGELOG.md#unreleased) require their own compatibility decision before release. Applications that inspect the route after dispatch can use the route returned by `Router.dispatch_with_route!`; middleware replacing a reply now preserves the answering route in logs and metrics.
