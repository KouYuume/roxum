# Performance status

The 0.6 target compares HTTP/1.1 saturation throughput and steady-state p99
with axum under equal CPU and memory budgets. The latest native measurements
cover commit `2d29678` on December 3. At two physical cores, routing and
dynamic JSON met the throughput target. At one core both missed it. None of
the four comparisons established the p99 target. The host has since changed
how it times HTTP/1 completion and polls between queued jobs. Its native
throughput, p99 and resource costs remain unmeasured.

The first-capture router prototype remains separate. On local arm64 Linux
it saved one allocation per parameterized request in the tested routes.
Peak live request-heap storage fell from 512 to 416 bytes on standard
routing and stayed at 896 bytes on dynamic JSON. The identical-binary
controls were too variable to decide whole-service peak memory or
throughput. [Local prototype results](plans/performance-0.6-findings.md#first-capture-prototype-under-repeated-http-load)

## 0.6 combined user-space candidate

On December 3 the committed candidate `2d29678` ran against the rebuilt
December 2 candidate and two identical axum labels. Eight rotating blocks put
each label in every position twice, at saturation and at the same four frozen
arrival rates as the [December 2 comparison](#06-system-call-and-clock-candidate).
All 256 primary trials passed. All four generator capacity checks passed in
32 additional trials. These results cover HTTP/1.1 routing and dynamic JSON
on native x86-64 Linux, with 64 connections and a 4 GiB service budget.
Intervals below are paired 95% intervals across blocks.
[Protocol](../bench/m13/remote.md#combined-user-space-candidate)

| Cores and workload | Candidate req/s (median) | Throughput new/previous | Throughput new/axum | Steady p99 new/axum |
|---|---:|---:|---:|---:|
| 1, routing | 157,485 | 1.077 [1.069, 1.084] | 0.853 [0.845, 0.861] | 1.177 [1.138, 1.217] |
| 1, dynamic-json | 142,503 | 1.061 [1.053, 1.070] | 0.915 [0.904, 0.925] | 1.071 [1.050, 1.093] |
| 2, routing | 268,988 | 1.088 [1.080, 1.095] | 1.013 [1.000, 1.026] | 1.100 [1.026, 1.179] |
| 2, dynamic-json | 247,367 | 1.063 [1.056, 1.071] | 1.082 [1.062, 1.103] | 1.047 [1.009, 1.086] |

| Cores and workload | Steady p99 new/previous | CPU/response new/previous | Peak MiB new − previous |
|---|---:|---:|---:|
| 1, routing | 0.953 [0.928, 0.979] | 0.942 [0.935, 0.949] | -0.170 [-0.199, -0.142] |
| 1, dynamic-json | 0.950 [0.933, 0.968] | 0.948 [0.939, 0.957] | -0.177 [-0.262, -0.093] |
| 2, routing | 1.010 [0.934, 1.092] | 0.961 [0.950, 0.973] | -1.126 [-1.943, -0.310] |
| 2, dynamic-json | 0.991 [0.966, 1.018] | 0.958 [0.949, 0.968] | -0.886 [-1.549, -0.224] |

The lower throughput bound exceeds 0.95 against axum on both two-core
workloads. Both one-core workloads remain below that target. No cell
establishes the steady p99 target against axum. Against the previous build,
all four cells pass the CPU and memory regression limits. Three also pass
the p99 limit. Two-core routing p99 remains unresolved.

These figures apply to `2d29678`. After this measurement, the host began
reading the monotonic clock again at HTTP/1 completion and at backlogged job
boundaries to enforce the configured timeouts. The performance impact of
those changes has not been measured on the comparison hosts.

### Two-core routing p99 control

At 146,830 req/s, the identical axum labels gave a steady p99 ratio of
1.009 [0.960, 1.061], outside the required [0.95, 1.05] interval. In block
order, the eight control/axum ratios were 0.991, 0.956, 1.134, 0.953,
1.024, 1.018, 1.054 and 0.960. The largest contrast occurred in block 3
with axum first and the control second (2.296 and 2.604 ms). Block 7
repeated that order with a ratio of 1.054. Both blocks with the control
first and axum last gave ratios near 0.96. Two observations per ordering
cannot isolate an order effect.

In block 3, CPU/response was 8.14 and 8.39 µs respectively. Median sampled
utilization averaged over the six generator CPUs was 30.9% and 29.1%. Across all
16 axum trials the generator recorded zero TCP retransmissions and the
server cgroup recorded zero throttle events. There were no recorded ENA
allowance events or generator interface drops/errors in the cell. All
32 trials delivered the offered load with 64 startup connections and zero
steady reconnects. The saved traces contain sorted corrected durations for each
phase. They cannot locate an individual slow response in the CPU sampling
timeline. The cause of the tail variation remains open.
All eight blocks contribute to the result.

At the one-core fixed routing rate the median user CPU/response was
3.06 µs for the candidate and 1.97 µs for axum. System CPU was 3.44 and
3.51 µs respectively. These counters include startup. The [local 64 KiB file checks](plans/performance-0.6-findings.md#current-file-service-against-the-december-1-guarded-build) verified response contents. Their timing controls lacked precision. The native file regression decision remains open.
The raw trials, phase traces, build manifests and summary are archived in
`reports/dec3-native.FdNX2X/`.

## 0.6 one-core pilot

On 2026-11-26 the v0.5.0 platform and the benchmark apps at `bc4b505`
ran on a c7i.2xlarge with one physical core assigned to the service and a
4 GiB limit. A separate c7i.4xlarge ran oha 1.16.0 on six physical cores.
Each label ran six times per workload in rotating order, with 64 HTTP/1.1
connections, 5 seconds of warmup and 30 seconds of measured traffic. All 36
trials passed the response checks. Neither host recorded ENA allowance events
during those trials.

| Workload | roxum median req/s | axum median req/s | Paired roxum/axum ratio (95% interval) | Fixed p99 test rate (req/s) |
|---|---:|---:|---:|---:|
| Routing | 113,108 | 185,649 | 0.608 [0.600, 0.616] | 79,175 |
| Dynamic JSON with middleware | 104,078 | 157,108 | 0.664 [0.657, 0.670] | 72,854 |

Ratios use the geometric mean of the six within-repetition throughput ratios
and a t interval on their logarithms. Relabeling the same axum binary gave
paired ratios of 0.985 [0.968, 1.003] for routing and 0.999 [0.986, 1.012]
for JSON. The final column rounds down 70% of the slower median. The [two-core pilot](#06-two-core-pilot) uses the retained normalization guard.

On December 1, the faster candidate (the identical axum binary) ran at the same
one-core server budget and concurrency. The generator alternated between six
and eight physical cores across four paired repetitions per workload, with
five seconds of warmup and 15 seconds of measurement per trial. The eight/six
throughput ratios and paired 95% t intervals were 1.002 [0.975, 1.029] for
routing and 0.995 [0.959, 1.032] for JSON. Both intervals fit the pilot's
0.95–1.05 capacity margin. All 16 trials passed with zero recorded ENA
allowance events and zero client interface drops or errors. This supports
using the six-core generator at the one-core pilot rates.

At those fixed rates, each of three rotating blocks included roxum, axum and
the identical axum control. All 18 trials passed the response checks and
delivered at least 99% of the configured rate during both warmup and measurement.
Neither host recorded ENA allowance events. The client recorded no interface
drops, errors or TCP retransmissions. The source and toolchain hashes matched
November's build. The axum executable hash also matched, while roxum's differed.

| Workload | roxum median p99 (ms) | axum median p99 (ms) | Paired roxum/axum p99 ratio (95% interval) | Paired axum control/axum (95% interval) |
|---|---:|---:|---:|---:|
| Routing | 27.08 | 3.46 | 6.72 [4.11, 10.97] | 1.32 [0.55, 3.17] |
| Dynamic JSON with middleware | 25.18 | 5.54 | 4.26 [3.41, 5.34] | 1.06 [0.63, 1.79] |

The p99 values include oha's latency correction. Both workloads showed a large
gap at matched load. The identical-binary control varied too widely across
three blocks to resolve the 5% release margin.

Routing is the first path to investigate. The service CPU deltas divided by
completed requests gave median estimates of 8.78 vs 5.33 µs/request on routing
and 9.56 vs 6.30 on dynamic JSON (roxum vs axum). The snapshot windows include
administrative gaps. The similar absolute CPU differences justify profiling
shared request processing alongside route dispatch at matched load. Attributing
the cost to a Roc operation requires a profile and an isolated experiment.
The pilot did not capture service memory peaks.

For scale, reaching 95% of the observed axum medians would require about
176,367 req/s on routing (+56%) and 149,252 req/s on JSON (+43%). If server
CPU alone limits throughput and its utilization stays constant, CPU time per
request would have to fall by about 36% (3.15 µs) and 30% (2.89 µs),
respectively. These estimates use the pilot medians to size hypotheses. The
[release decision](plans/performance-0.6.md) still requires paired intervals
and fixed-rate p99 measurements.

Both servers passed the separate 64 KiB file smoke test. Both also incremented
the server outbound and client inbound bandwidth allowance counters on one core
at payload rates of 12.24 Gbit/s (roxum) and 12.34 Gbit/s (axum). The [file saturation comparison](#06-file-serving) used a higher-bandwidth pair.

### Routing CPU profile at matched load

On December 1, one instrumented trial per server used the pilot's 79,175 req/s
routing rate. Both sustained at least 99% of that rate. Sources and toolchains
matched the latency pilot. The rebuilt roxum executable had a different hash.
During each 30-second load, Linux perf sampled the service cgroup's CPU clock at 199 Hz for 16 seconds
on its assigned core. No samples were lost. Splitting the estimated CPU time by
where the sampled instruction ran gives:

| Service | Samples | User-space CPU (s) | Kernel CPU charged to the service (s) |
|---|---:|---:|---:|
| roxum | 2,139 | 5.71 | 5.03 |
| axum | 1,372 | 2.50 | 4.40 |

About 3.2 of the 3.9 additional CPU seconds fell in user space in this pair.
The clearest source-level lead was the request heap: 107 roxum samples (5.0%)
fell in its allocation function, and 82 of those mapped to slab-header
initialization in [`newSlab`](../platform/host/allocator/request_heap.zig).
The largest individual roxum symbol (5.2%) was generated Roc code without
a source-line mapping.

This profile measures time on CPU. Explaining the p99 gap also requires
measuring waiting and queueing along the request path. Kernel work outside
the service cgroup is outside this profile.

### Slab reuse on the routing path

Local Linux counters on the production request heap recorded the following
slab initializations per request. Each process served 21 sequential requests
on one connection. All 20 requests after the first gave the same counts in
three fresh processes per workload and build, on both arm64 and emulated x86-64
with 4 KiB pages.

| Workload and build | 32-byte slots | 64-byte slots | 128-byte slots | Total slab initializations |
|---|---:|---:|---:|---:|
| Routing, `/r57/items/42` | 4 | 1 | 1 | 6 |
| Routing, skip decoding captures without a percent sign | 6 | 1 | 1 | 8 |
| Plaintext, either build | 0 | 2 | 1 | 3 |

Every warm initialization reused a cached page, and every emptied slab
returned its page to the cache. In the baseline, four 32-byte allocations
each needed a slab initialization, while eight 128-byte allocations shared
one initialization. Other size classes required none. The diagnostic change
increased the 32-byte count on this route.

Paired allocation and last-free stacks on arm64 identified two sites. Three
pairs came from `normalize_segment`, once for each of `r57`, `items` and `42`.
The generated code copied the short inline string to a byte list, scanned for
`%` and released the list. The fourth pair came from the input byte list in
`percent_decode` for the captured `42`; the list was released after the decode
loop. Each pair ended before the next allocation.

In a separate build, checking `Str.contains(segment, "%")` before converting
the segment to bytes removed all three normalization pairs. The 32-byte count
fell from four to one for the ordinary capture and from four to two for
`%34%32`. Adding the same guard to the capture decoder raised the ordinary
count to two. All three builds passed 23 path checks.

### Routing comparison with the string guard

On December 1, two uninstrumented speed builds at `bc4b505` differed only in
the normalization guard. Each experiment used the one-core pilot setup, with
six rotating blocks of baseline, candidate and a second baseline label.
All 36 trials passed the response checks. All fixed-rate trials reached 99%
of the target in both warmup and measurement.

| Metric (per-trial median) | Baseline | Candidate | Paired candidate/baseline (95% interval) | Identical baseline control/baseline (95% interval) |
|---|---:|---:|---:|---:|
| Saturation throughput (req/s) | 113,744 | 120,121 | 1.057 [1.051, 1.064] | 0.994 [0.977, 1.011] |
| Corrected p99 at 79,175 req/s (ms) | 22.65 | 20.90 | 0.956 [0.646, 1.416] | 0.973 [0.825, 1.148] |

Throughput improved in all six blocks. At matched load, estimated service CPU
fell from 8.61 to 8.12 µs per completed request. The candidate's p99 was lower
in three blocks and higher in three. Both p99 intervals extend beyond 1.05,
so these trials cannot rule out a 5% regression. End-of-trial cgroup memory
was similar. Peak memory was unavailable in that experiment.

#### Where the fixed-rate tail accumulated

Across the 12 identical-binary trials above, corrected p99 ranged from 19.47
to 27.23 ms, while p99 from recorded request start to first body data was
0.71–0.76 ms. No trial recorded server CPU throttling or ENA allowance events.
Three follow-up 30-second runs used a single rebuilt baseline and oha's
per-request timestamps at the same load and budgets:

| Routing trial | Completed req/s | Corrected p99 (ms) | Recorded start to completion p99 (ms) | Slowest 1% spending over half their time before recorded start |
|---|---:|---:|---:|---:|
| 1 | 79,170 | 40.62 | 0.715 | 99.3% |
| 2 | 79,170 | 36.57 | 0.736 | 99.3% |
| 3 | 79,167 | 39.33 | 0.720 | 99.4% |

In every run, the client recorded gaps between completions of 23 ms near
524,288 completions, 48–50 ms near 1,048,576, and 98–103 ms near 2,097,152.
Each gap began within eight completions of the corresponding power of two.
Startup also contributed 41–48% of the slowest 1% in these runs. Removing
startup alone would still leave the later stalls.

oha 1.16.0 buffers results in an unbounded queue until fixed-rate, no-TUI
traffic ends. A diagnostic build let the same executable reserve 2,400,000
result slots before issuing requests. Both settings kept the rate-token
queue, latency correction and request accounting unchanged. See the
[oha collector](https://github.com/hatoo/oha/blob/v1.16.0/src/lib.rs#L738-L773)
and the [timestamp definitions](../bench/m13/remote.md#fixed-rate-latency-measurements).

Six rotating blocks compared the default allocation and two labels with
identical reserved storage. All 18 trials used the same roxum binary and
one-core budget on a fresh pair of hosts in Tokyo zone 1c. Each trial met
the warmup and measurement rate gates, completing 79,168–79,172 req/s
during measurement. No ENA allowance events were recorded.

| Result queue | Median corrected p99 (ms) | Trial range (ms) |
|---|---:|---:|
| Default allocation | 59.40 | 55.49–70.06 |
| Reserved | 18.45 | 10.89–42.46 |
| Reserved, identical control | 1.98 | 1.77–40.32 |

The first two blocks recorded every completed request. Within 32 completions
of the three queue-growth thresholds above, the two default traces had gaps
of 32–33, 63–67 and 123–132 ms respectively. The largest gap in any of
those windows across the four reserved traces was 1.26 ms. This isolates
result-queue growth as the cause of the count-aligned pauses. In the
reserved traces, 95–100% of requests in the slowest 1% received their
rate token in the first second.

The paired corrected-p99 ratio was 0.340 [0.196, 0.589] for reserved/default
and 0.249 [0.054, 1.155] for the identical control/reserved (95% intervals).
The latter interval exceeds the 5% tolerance for a whole-run comparison.

#### Steady-state routing latency control

At the same rate and budgets, two labels ran the identical server and client
binaries in six alternating pairs. Each 35-second oha run reserved 2.8 million
result slots and kept one connection pool. The first 5 seconds and the following
30 seconds were defined before measurement. All 12 trials reached 99% of the
target in both phases. Each opened 64 connections during startup and zero during
measurement. The per-request traces accounted for all 33,252,822 HTTP 200
responses and reproduced each whole-run corrected p99.

| Phase | Corrected p99 range across 12 trials |
|---|---:|
| First 5 seconds | 32.55–86.46 ms |
| Following 30 seconds | 1.58–1.69 ms |
| Full 35 seconds | 1.71–32.93 ms |

The two labels' median steady-state p99s were 1.635 and 1.639 ms. The paired
B/A ratio was 1.012 (95% interval 0.988–1.036), within the prespecified
0.95–1.05 precision target for this workload.

#### Normalization guard decision

roxum now checks for a percent sign before converting a path segment to bytes.
The guard improved routing saturation throughput by 5.7% in the earlier
comparison. The follow-up used six rotating blocks per workload, each with
the baseline, guard and an identical baseline control. Both controls resolved
the 5% steady-state p99 margin.

| One-core workload | Load (req/s) | Steady p99, baseline → guard (ms) | Guard/baseline p99 (95% interval) | Control/baseline p99 (95% interval) |
|---|---:|---:|---:|---:|
| Routing | 79,175 | 1.716 → 1.670 | 0.968 [0.920, 1.019] | 0.992 [0.952, 1.034] |
| Dynamic JSON with middleware | 72,854 | 1.733 → 1.682 | 0.972 [0.944, 1.001] | 0.994 [0.962, 1.028] |

All 36 trials met the offered-load and response checks. Each opened 64
connections during startup and reused them throughout measurement. Recomputed
whole-run p99s matched oha for all 95,776,148 measured responses. Median
startup p99s (baseline → guard) were 66.5 → 59.0 ms for routing and
47.6 → 61.4 ms for JSON. Startup variation leaves those differences unresolved.

Estimated service CPU per completed request fell from 9.97 to 9.50 µs for
routing and 10.87 to 10.57 µs for JSON. The upper 95% bounds on the paired
increases in whole-cgroup peak memory were 65 and 163 KiB, respectively,
within the 1 MiB allowance. These results support retaining the guard.

### One-core steady-state latency at matched load

On December 1, six rotating blocks per workload compared the guarded build
with axum and a second copy of the same axum binary at the original pilot
rates. The first 5 seconds covered connection startup. The following 30 seconds
measured steady-state latency.

| Workload | Load (req/s) | Median steady p99, roxum / axum (ms) | roxum/axum (paired 95% interval) | Identical axum control/axum (95% interval) |
|---|---:|---:|---:|---:|
| Routing | 79,175 | 1.558 / 1.044 | 1.493 [1.451, 1.537] | 0.997 [0.985, 1.008] |
| Dynamic JSON with middleware | 72,854 | 1.591 / 1.126 | 1.417 [1.368, 1.467] | 1.021 [0.997, 1.045] |

Both controls resolved the 5% margin. Both roxum/axum intervals lay entirely
above 1.05. Estimated service CPU per response was 8.94 / 6.04 µs for routing
and 9.88 / 7.00 µs for JSON (roxum / axum). Median whole-cgroup peaks were
5.51 / 6.73 MiB and 5.52 / 6.71 MiB, respectively.

All 36 trials reached at least 99% of the offered rate in both phases and
reused all 64 connections throughout the steady phase. Neither host recorded
ENA allowance events, and the client recorded zero interface drops or errors.
The distributions accounted for all 95,776,145 HTTP 200 responses and reproduced
oha's whole-run p99 in every trial.

### One-core saturation throughput with the normalization guard

On December 1, the guarded build ran at saturation on one physical core with
a 4 GiB limit. Six rotating blocks per workload included roxum, axum and an
identical axum control. A separate check on the faster server (axum) alternated
between six and eight physical generator cores for four pairs per workload.
All 36 comparison trials and 16 capacity trials passed their response checks.
Neither host recorded ENA allowance events, and the client recorded zero
interface drops or errors.

| Workload | Median req/s, roxum / axum | roxum/axum (paired 95% interval) | Identical axum control/axum | Eight/six generator cores |
|---|---:|---:|---:|---:|
| Routing | 117,429 / 180,511 | 0.657 [0.630, 0.686] | 1.016 [0.971, 1.064] | 0.997 [0.948, 1.048] |
| Dynamic JSON with middleware | 93,057 / 138,638 | 0.671 [0.665, 0.678] | 1.002 [0.995, 1.009] | 0.994 [0.951, 1.040] |

Dynamic JSON missed the 0.95 throughput target with both control intervals
inside [0.95, 1.05]. Routing showed a similar gap, but both control intervals
extended outside those bounds, leaving the initial routing comparison inconclusive.

At their respective saturation rates, median service CPU per response was
8.45 / 5.47 µs for routing and 10.68 / 7.15 µs for JSON (roxum / axum).
Median whole-cgroup peaks were 5.34 / 6.69 MiB and 5.42 / 6.33 MiB.

An independent routing repeat used 12 rotating blocks and eight generator
pairs under the same conditions. Median throughput was 112,739 req/s for roxum
and 176,391 for axum. The paired ratio of 0.642 [0.636, 0.647] missed the
0.95 target. Both controls resolved the margin: identical axum binaries gave
1.010 [1.001, 1.018], and eight/six generator cores gave 1.012 [0.996, 1.028].
All 36 comparison trials and 16 generator trials passed the response and
network checks. Median CPU per response was 8.82 / 5.61 µs and median
whole-cgroup peak memory was 5.49 / 6.56 MiB (roxum / axum).

### Request ID cost on the guarded build

A local arm64 Linux diagnostic ran the same speed-built server with two
startup policies. Every request supplied the same valid 32-character
`x-request-id`. Handler probes confirmed that `Generate` produced fresh IDs
and `TrustIncoming` used the supplied ID. Tracing 200 and 1,200 serial routing
requests counted exactly 200 and 1,200 successful 16-byte `getrandom` calls
under `Generate`, and zero under `TrustIncoming`.

Separate untraced runs pinned the server to one CPU and oha to four others.
Each of 12 paired blocks alternated policy order across blocks, warmed each
fresh server with 20,000 requests, then measured process-tree CPU time over
180,000 completed requests on 64 connections.

| Workload | Median CPU, Generate / TrustIncoming (µs/request) | Paired mean difference, Generate minus TrustIncoming (95% interval, µs/request) |
|---|---:|---:|
| Routing | 8.91 / 8.72 | 0.28 [−0.26, 0.82] |
| Dynamic JSON with middleware | 10.12 / 9.76 | 0.67 [0.09, 1.25] |
| Plaintext | 8.43 / 7.54 | 0.70 [−0.02, 1.41] |

The routing interval includes zero. The experiment isolates the policy switch,
including header lookup and ID formatting. It establishes the syscall count
but leaves its contribution to the native x86-64 routing gap unresolved.
Release comparisons use the default fresh-ID policy.

### Routing cost of a single path parameter

Three local arm64 Linux speed builds served the same `GET /r57/items/42`
with the same two-byte text response, default ID policy and 99 neighboring
item routes. Only the selected endpoint varied. All three used pure handlers.
A separate request for `/r57/items/73` returned 404, `42` and `73`,
respectively, confirming which path each build exercised.

| Selected endpoint and reply | User instructions/request, median of 3 | Request-heap slot allocations/request | Slab initializations/request |
|---|---:|---:|---:|
| Literal `42`, return constant | 26,139 | 6 | 2 |
| Capture `{id}`, return constant | 29,863 | 11 | 4 |
| Capture `{id}`, return captured value | 30,081 | 10 | 3 |

Callgrind compared 2,000 and 12,000 completed requests per build. Both capture
variants executed more instructions than the literal route in every repetition.
In separate counter builds, allocation and initialization counts were identical
across 60 warm requests per variant. All three also returned `42` for
`%34%32`. That escaped input added two slot allocations and one slab initialization
per request in each build.

The capture path incurred extra work even when the handler ignored the value.
The counters cover the whole request, including reply construction. They do not
isolate the cost of decoding or reading the value. In 16 uninstrumented blocks
of 240,000 requests per label, the identical literal binary's CPU-time ratio
was 1.037 [0.965, 1.113], outside the required 5% precision. The CPU-time
contribution to the native routing gap remains unresolved.

#### Where the extra allocations occur

For the ordinary capture `42`, allocation and release stacks reproduced the
six literal-route slots and ten capture-route slots in all 18 requests per
build. Five allocations appeared on the capture path:

| Operation | Request-heap slot |
|---|---:|
| Append the raw segment to the trie's capture list | 128 B |
| Convert the short string to input bytes for percent decoding | 32 B |
| Append decoded bytes to the output list | 128 B |
| Split the decoded value on `/` to check path safety | 64 B |
| Append the name and decoded value to the handler's parameter list | 128 B |

The three list reservations had element widths of 24, 1 and 48 bytes,
respectively. The response released the decoded byte allocation when the
handler returned the capture. The literal reply allocated a separate 32-byte
slot for its body, accounting for the net difference of four.

Two diagnostic changes kept the public parameter list intact. One returned the
original string for captures without `%`. The other checked a slash-free value
directly for NUL, `.` and `..`, retaining the segment checks for values
containing `/`.

| Diagnostic build | Slots for `42` | Slots for `%34%32` | User instructions/request for `42` (median of 3) |
|---|---:|---:|---:|
| Current capture handler | 10 | 12 | 29,985 |
| Skip decoding unescaped captures | 10 | 12 | 29,409 |
| Check slash-free values directly | 9 | 11 | 28,993 |
| Both changes | 8 | 11 | 28,347 |

Skipping decoding alone moved allocations into validation and reply construction.
Together the changes removed two allocations and used 5.5% fewer instructions
on the ordinary capture. All four speed builds passed 35 path checks, including
encoded separators, NUL, invalid UTF-8 and request-target length boundaries.

In a local arm64 Linux VM, the combined changes increased saturation throughput
for both spellings of the same capture. Each path ran for 12 balanced blocks
with uninstrumented speed builds, one server vCPU and 64 connections. Each
block included the current binary twice under different labels as a control.
Rates are block medians; changes and 95% intervals use paired block ratios.

| Capture | Current → candidate (req/s) | Throughput change (95% interval) | Identical-binary throughput change (95% interval) | Service CPU/request change (95% interval) |
|---|---:|---:|---:|---:|
| `42` | 120,208 → 123,199 | +3.6% (+1.9% to +5.4%) | −0.1% (−2.1% to +1.9%) | −3.5% (−5.1% to −1.9%) |
| `%34%32` | 118,261 → 120,826 | +3.7% (+0.6% to +6.8%) | +0.8% (−2.3% to +4.1%) | −3.2% (−5.8% to −0.5%) |

All 43.2 million measured requests returned HTTP 200 with two body bytes.
Both control intervals met the predeclared ±5% throughput margin.

**Adoption decision: hold the combined change.** A fixed-rate follow-up in
the same local VM could resolve a 5% memory regression for file serving only.
For steady-state p99, even two labels running the current binary failed the
±5% precision check on every workload.

| Workload | Requests/s | Steady p99, current → candidate (ms, medians) | Candidate/current p99 (95% interval) | Identical-binary p99 ratio (95% interval) |
|---|---:|---:|---:|---:|
| Routing, `42` | 100,066 | 5.12 → 4.35 | 0.816 (0.648–1.026) | 0.937 (0.841–1.045) |
| Routing, `%34%32` | 99,718 | 4.34 → 4.35 | 1.087 (0.930–1.270) | 1.195 (0.948–1.508) |
| Dynamic JSON | 90,944 | 4.54 → 5.05 | 1.078 (0.823–1.414) | 0.985 (0.775–1.251) |
| File, 64 KiB | 20,564 | 3.39 → 4.16 | 1.320 (0.867–2.008) | 1.035 (0.686–1.563) |

Six balanced blocks per workload used 70% of the slower local saturation
median. Each trial kept one connection pool for 2 seconds of startup and
4 seconds of measurement. Both phases delivered at least 99% of the target
in all 72 trials. The traces accounted for all 33,613,087 HTTP 200 responses
and reproduced each whole-run corrected p99.

The saved traces locate the variation on the client clock. For each trial,
split the duration of the same steady-state requests ranked between the
98.9th and 99.1st percentiles at oha's recorded request start. The table
shows medians across the 12 identical-binary trials. Count a request as
active from recorded start up to completion. Within each trial, weight
occupancy during the pre-start wait by the time each selected request waited.

| Workload | Time before recorded start near p99 | Tokens issued with 64 active | Mean active during wait (of 64) | Wait time with 64 active |
|---|---:|---:|---:|---:|
| Routing, `42` | 90.9% | 72.8% | 63.7 | 70.5% |
| Routing, `%34%32` | 90.6% | 77.2% | 63.7 | 72.1% |
| Dynamic JSON | 89.6% | 66.0% | 63.7 | 72.4% |
| File, 64 KiB | 11.6% | 6.1% | 56.3 | 76.2% |

For all six pairs on each small response, the pre-start interval accounted
for the larger change near p99. The pool was nearly full throughout those
waits. File serving
had the larger pre-start change in three of six pairs. Its post-start
interval includes server work, transport and client completion.

Doubling the pool on ordinary routing left the p99 precision check unresolved.
At 100,066 requests/s, eight balanced blocks repeated the same current binary
twice at each pool size. All 32 trials met the rate gates in both phases and
returned 19,208,985 HTTP 200 responses. The table gives trial medians and
paired 95% intervals for the 128/64 ratio.

| Timing | 64 connections | 128 connections | Paired ratio (95% interval) |
|---|---:|---:|---:|
| Steady corrected p99 | 4.39 ms | 4.67 ms | 0.887 (0.613–1.284) |
| Mean wait before start near p99 | 3.96 ms | 3.64 ms | 0.778 (0.523–1.157) |
| Mean start to completion near p99 | 0.45 ms | 0.94 ms | 2.061 (1.874–2.267) |

During pre-start waits near p99, mean occupancy rose from 63.6 of 64 to
127.7 of 128. The identical-binary p99 intervals exceeded the ±5% precision
margin at both sizes (0.441–1.260 and 0.770–1.496). The paired difference
in absolute within-block log ratios also crossed zero (95% interval
−0.638 to +0.520). Keep the standard 64 connections for comparisons.

Halving the rate freed connection slots and reduced latency, but the
identical-binary control still missed the ±5% precision target. Eight
interleaved blocks repeated the current binary twice at each rate with 64
connections. All 32 trials met both phase rate gates (14,407,342 HTTP 200
responses). The lower rate is a diagnostic setting.

| Requests/s | Mean active slots over steady phase | Mean active slots during waits near p99 | Mean wait near p99 | Steady p99 | Identical-binary p99 ratio (95% interval) |
|---:|---:|---:|---:|---:|---:|
| 100,066 | 42.7 | 63.7 | 4.09 ms | 4.51 ms | 0.908 (0.661–1.247) |
| 50,033 | 25.3 | 61.3 | 0.96 ms | 1.68 ms | 1.195 (1.019–1.401) |

Values are trial medians. The paired half/full p99 ratio was 0.366
(95% interval 0.293–0.458). Even at half rate, requests near p99 spent
66.5% of their pre-start wait with all slots occupied. Lowering average
occupancy alone did not establish a local p99 adoption check.

Peak summed process-tree RSS was sampled every 250 ms and includes shared
pages once per process. For file serving the candidate/current ratio was
0.995 (95% interval 0.988–1.003), with an identical-binary interval of
0.996–1.009. RSS controls for both routing inputs and dynamic JSON exceeded
the precision margin. Before another candidate comparison, establish that
the control resolves ±5% for p99 and for memory on the smaller responses.

## 0.6 two-core pilot

On December 1 the guarded roxum build and axum ran on the same two physical
cores with a 4 GiB limit. Six rotating blocks per workload included a second
label for the same axum binary. Each trial used 64 HTTP/1.1 connections, a
5-second warmup and 30 seconds at saturation. All 36 passed the response
checks, with zero ENA allowance events and zero client interface drops or errors.

| Workload | roxum median req/s | axum median req/s | roxum/axum (paired 95% interval) | Identical axum control/axum (95% interval) |
|---|---:|---:|---:|---:|
| Routing | 209,758 | 263,040 | 0.798 [0.786, 0.810] | 1.010 [0.992, 1.028] |
| Dynamic JSON with middleware | 193,298 | 226,012 | 0.853 [0.841, 0.865] | 0.999 [0.987, 1.011] |

Estimated service CPU per completed request was 9.47 vs 7.26 µs for routing
and 10.30 vs 8.50 µs for JSON (roxum vs axum). Median whole-cgroup peaks
were 14.61 vs 6.55 MiB and 13.91 vs 7.08 MiB, respectively. These saturation
measurements cover different completed rates on each server.

Axum was faster on both workloads. A separate capacity check kept its server
running for four alternating pairs per workload, varying the generator from
six to eight physical cores. All 16 trials passed. The eight/six throughput
ratios were 0.998 [0.981, 1.015] for routing and 0.995 [0.966, 1.025] for
JSON, both within the 5% capacity margin. Neither side recorded ENA allowance
events, and the generator recorded zero interface drops and errors.

### Two-core steady-state latency at matched load

Each workload ran at 70% of the slower saturation median, rounded down.
Six rotating blocks compared the guarded roxum binary, axum and an identical
axum control. Each trial opened 64 connections during the first 5 seconds
and reused them for the following 30 seconds. Both phases reached at least
99% of the offered rate in all 36 trials. All 177,742,756 HTTP 200 responses
were accounted for, and the full-run corrected p99 reconstructed from the
phase distributions matched oha in every trial. Neither host recorded ENA
allowance events, and the client recorded zero interface drops or errors.

| Workload | Load (req/s) | Median steady p99, roxum / axum (ms) | roxum/axum (paired 95% interval) | Identical axum control/axum (95% interval) |
|---|---:|---:|---:|---:|
| Routing | 146,830 | 1.781 / 1.755 | 1.016 [0.990, 1.043] | 0.998 [0.977, 1.020] |
| Dynamic JSON with middleware | 135,308 | 1.780 / 1.576 | 1.119 [1.099, 1.140] | 1.000 [0.983, 1.018] |

Both controls resolved the 5% margin. Routing met the steady-state p99
target at this load while still missing the saturation throughput target.
For dynamic JSON the entire p99 interval exceeded 1.05. At matched load
the estimated service CPU per response was 10.95 / 8.78 µs for routing and
11.95 / 9.96 µs for JSON (roxum / axum). Separately, median startup p99s
were 65.4 / 43.9 ms and 58.7 / 42.7 ms. The startup controls were too
variable to resolve a 5% difference.

## 0.6 system-call and clock candidate

On 2026-12-02 the working-tree candidate ran natively against axum and against
the guarded build it replaces. The candidate reads random bytes for generated
request IDs 256 at a time, lets a Roc thread with jobs of its own waiting look
at the poller once per millisecond or 64 jobs, shares clock reads at the start
and the response of a request, and applies the deferred HTTP/2 head flag,
capture short paths and plain reply classification. Baseline, candidate and
axum were built on the server from `bc4b505` with the same toolchain lock; the
candidate differs by its platform patch only.

Hosts and budgets were those of the earlier pilots: a c7i.2xlarge server with
one physical core, then two, and 4 GiB; a c7i.4xlarge generator on six physical
cores; 64 HTTP/1.1 connections. Saturation ran candidate, axum and an identical
axum control for 30 seconds after 5 seconds of warmup. Fixed-rate trials added
the baseline and used the frozen rates, with steady-state latency taken from
the 30 seconds after the first 5 of one uninterrupted run. Each cell has six
rotating blocks. All 168 trials passed the response, error, offered-rate and
connection gates. Ratios are geometric means of within-block ratios with 95% t
intervals.

| Cores and workload | Candidate req/s | axum req/s | Candidate / axum throughput | Control / axum |
|---|---:|---:|---:|---:|
| 1, routing | 144,948 | 185,237 | 0.790 [0.775, 0.806] | 0.998 [0.976, 1.021] |
| 1, dynamic JSON | 135,081 | 157,725 | 0.856 [0.842, 0.871] | 1.011 [0.992, 1.031] |
| 2, routing | 250,832 | 265,393 | 0.943 [0.931, 0.956] | 1.005 [0.995, 1.014] |
| 2, dynamic JSON | 232,761 | 227,860 | 1.020 [1.007, 1.033] | 1.003 [0.996, 1.010] |

Two-core dynamic JSON meets the throughput target. Two-core routing misses it
by its lower bound; both one-core workloads miss it. The earlier guarded build
measured 0.642, 0.671, 0.798 and 0.853 in the same four cells.

| Cores and workload | Steady p99 ms: baseline / candidate / axum | Candidate / axum p99 | Control / axum p99 | Candidate / baseline p99 | Candidate / baseline CPU per response | Peak memory, candidate − baseline (MiB) |
|---|---:|---:|---:|---:|---:|---:|
| 1, routing at 79,175 req/s | 1.401 / 1.110 / 0.881 | 1.258 [1.229, 1.287] | 0.985 [0.959, 1.013] | 0.796 [0.776, 0.816] | 0.839 [0.832, 0.847] | 0.02 [−0.07, 0.10] |
| 1, dynamic JSON at 72,854 req/s | 1.409 / 1.130 / 0.939 | 1.200 [1.167, 1.235] | 1.030 [0.977, 1.086] | 0.801 [0.786, 0.816] | 0.821 [0.815, 0.827] | 0.05 [−0.02, 0.13] |
| 2, routing at 146,830 req/s | 1.721 / 1.781 / 1.722 | 1.031 [1.012, 1.050] | 1.001 [0.984, 1.018] | 1.027 [1.013, 1.040] | 0.904 [0.895, 0.913] | −0.73 [−2.88, 1.42] |
| 2, dynamic JSON at 135,308 req/s | 1.563 / 1.592 / 1.524 | 1.044 [1.025, 1.063] | 0.984 [0.978, 0.991] | 1.012 [0.974, 1.052] | 0.872 [0.861, 0.883] | −1.49 [−2.52, −0.47] |

Two-core routing meets the p99 target with its upper bound at the margin
(1.0499). Two-core dynamic JSON misses it by its upper bound, and both one-core
workloads miss it. The one-core dynamic JSON control exceeded ±5%, so that p99
ratio against axum is not interpretable at this precision.

Against the baseline, the candidate meets the p99 and CPU limits in three cells
and the memory limit on one core. Two-core dynamic JSON leaves p99 unresolved
at 1.05 (upper bound 1.052), and the two-core routing memory interval is wider
than 1 MiB. On two cores the candidate's routing p99 is 2.7% above the
baseline's, inside the limit; its median latency is 9% lower.

At matched load the candidate's system time per response equals axum's within
the intervals in all four cells. The remaining CPU difference is user time: on
one core 3.43 against 1.93 µs per routing response and 3.89 against 2.73 for
dynamic JSON.

Deviations from the frozen protocol: the generator's per-trial ENA counters
were not collected because `ethtool` was not on the service path. Both hosts'
allowance-exceeded counters read zero for the whole boot after the last trial,
the server's per-trial counters were zero, and the generator recorded no
interface drops or errors. With four labels and six blocks the fixed-rate
rotation is not fully balanced. File serving was not rerun; this host pair is
network-limited for it. The local artifacts are under
`reports/dec2-native.*/`, including the protocol, patches, raw trials and
build manifests.

## 0.6 file serving

On December 1 the guarded roxum build and axum served the same warmed 64 KiB
file between two c6in.4xlarge hosts in one availability zone. Each server had
4 GiB and one or two physical cores. Six rotating blocks per budget compared
roxum, axum and an identical axum control with 64 HTTP/1.1 connections,
5 seconds of warmup and 30 seconds at saturation.

| Cores | Median req/s, roxum / axum | Payload GB/s, roxum / axum | Paired throughput ratio (95% interval) | Fixed p99 test rate (req/s) |
|---|---:|---:|---:|---:|
| 1 | 23,841 / 21,048 | 1.562 / 1.379 | 1.130 [1.120, 1.141] | 14,733 |
| 2 | 29,828 / 27,606 | 1.955 / 1.809 | 1.085 [1.071, 1.098] | 19,324 |

Both budgets met the 0.95 throughput target. All 36 comparison trials passed
response and payload-byte checks. The highest sampled receive rate across the
probes, capacity checks and comparison trials was 16.60 Gbit/s against a
25 Gbit/s baseline. Neither host recorded ENA allowance events, and the client
recorded zero interface drops or errors. Four alternating pairs on the faster
server (roxum) gave eight/six generator-core ratios of 1.000 [0.996, 1.004]
and 0.994 [0.974, 1.014] on one and two server cores. The identical axum
control intervals were [0.995, 1.020] and [0.979, 1.035].

Median service CPU per response was 41.83 / 47.39 µs on one core and
64.40 / 69.76 µs on two cores (roxum / axum). Median whole-cgroup peak
memory was 15.28 / 32.95 MiB and 24.87 / 33.01 MiB, respectively.

### File latency at matched load

Each fixed load was 70% of the slower saturation median, rounded down.
Six rotating blocks per budget used the same warmup and candidates. Each
35-second run opened 64 connections in the first 5 seconds and reused them
throughout the 30-second steady interval.

| Cores | Load (req/s) | Median steady p99, roxum / axum (ms) | Paired p99 ratio (95% interval) | Identical axum control/axum (95% interval) |
|---|---:|---:|---:|---:|
| 1 | 14,733 | 1.361 / 1.411 | 0.965 [0.955, 0.975] | 1.016 [0.989, 1.044] |
| 2 | 19,324 | 1.646 / 1.841 | 0.904 [0.855, 0.956] | 1.005 [0.965, 1.046] |

Both controls resolved the 5% margin, and both budgets met the p99 target.
All 36 trials sustained at least 99% of their configured load in each phase.
The phase distributions accounted for all 21,455,393 HTTP 200 responses of
65,536 bytes and reproduced oha's whole-run p99 in every trial. Neither host
recorded ENA allowance events, and the client recorded zero drops or errors.
At matched load, median service CPU per response was 41.56 / 46.05 µs
on one core and 62.28 / 71.18 µs on two cores (roxum / axum).

## Fixed-response HTTP throughput

Measured on 2026-11-06, with that day's improvements to the per-request cost.

| Workload | Connections | roxum req/s | axum req/s | roxum / axum (95% interval) |
|---|---:|---:|---:|---|
| plaintext | 64 | 216,198 | 262,406 | 0.82 [0.80, 0.84] |
| json (pre-encoded) | 64 | 218,086 | 263,277 | 0.83 [0.82, 0.84] |
| routing (`/r57/items/42` of 100 routes) | 64 | 187,479 | 257,266 | 0.73 [0.72, 0.73] |
| keep-alive-heavy | 16 | 172,320 | 179,449 | 0.96 [0.89, 1.05] |
| many-connections | 1000 | 200,752 | 264,590 | 0.76 [0.74, 0.79] |

Throughput is the median of four trials. Intervals are 95% t intervals of the
per-repetition log ratio. The p99 latency, as the median of the trials' p99
values, was:

| Workload | roxum | axum |
|---|---:|---:|
| plaintext | 0.48 ms | 0.35 ms |
| routing | 0.55 ms | 0.36 ms |
| many-connections | 9.9 ms | 24.5 ms |

A 32 KiB echo at a fixed 5,000 requests/s used 35–37 µs of server CPU per
request for roxum and 32–33 µs for axum. Its throughput at saturation is not
reported: there, both reached the instances' network bandwidth allowance, which
does not measure the server.

In the same session, roxum without those improvements ran plaintext at 206,970
req/s. The improvements made it 1.044 [1.029, 1.059] times as fast, and a
copy of the same binary under another label measured 1.001 [0.971, 1.033].

## Conditions

- AWS ap-northeast-1, one cluster placement group. The server was a
  c7i.2xlarge (Xeon Platinum 8488C) and the load generator a c7i.4xlarge.
  Traffic used private addresses directly; the server's 8080 was the only
  inbound port.
- Each server ran in a fresh systemd service limited to CPUs 2–3 (two physical
  cores), a 200% CPU quota, 4 GiB of memory and no swap.
- oha 1.16.0 over HTTP/1.1, 20 seconds after 5 seconds of warmup. Four trials
  per server and workload, with the order of servers rotated. Every trial
  returned only 200 responses with no errors.
- Toolchains: Zig 0.16.0 and Roc nightly-2026-10-18-1df370f (the pinned ones),
  Rust 1.99.1. roxum's host is built ReleaseSafe; axum in release mode with LTO.
- Both servers run the routes in `bench/m13/app.roc` and `bench/m13/axum`.
  These are fixed responses. The json workload sends a pre-encoded body and
  does not measure serialization.

## Where the difference is

At saturation on plaintext, `perf stat` over the server's CPUs counted per
request:

| | roxum | axum |
|---|---:|---:|
| user-space cycles | 16,858 | 11,216 |
| kernel cycles | 17,140 | 16,032 |
| user-space instructions | 25,075 | 13,136 |
| `epoll_pwait` / `epoll_wait` calls | 0.99 | 0.03 |
| `getrandom` calls | 0.99 | 0 |

The request counts used for these ratios are approximate, so read the values to
two significant figures.

- About half of the server's cycles are in the kernel for both, mostly network
  processing. roxum also makes two system calls per request that axum avoids:
  it polls its event queue after each request, and it reads the operating
  system's random source for each request ID.
- In user space, roxum executes about twice axum's instructions per request,
  at a higher rate per cycle. A sampled cycle profile puts reading the clock
  (about 7% of user-space cycles) among the larger costs, together with HTTP
  parsing, Roc's request handling and request allocation.
- Most of the instructions those improvements removed executed
  quickly: user-space instructions fell by 20%, and user-space cycles by 7.5%.

## Build time and binary size

Measured on 2026-11-06 on the sources of roxum 0.1.0, with Roc
nightly-2026-11-04-2622062.
Each server is the small app of the throughput tests (`bench/m13/app.roc`, 63
lines; `bench/m13/axum`, 38; `bench/m13/go`, 50). Seconds are the median of three runs
([`bench/m13/compile.py`](../bench/m13/compile.py)).

- **First build**: every cache the build writes is new and empty. axum compiles its
  dependency crates and Go its standard library; downloads are not timed. roxum
  compiles the platform's Roc modules, but not its host: an app gets the host
  built, in the platform's bundle. Building the host from source, once, is the last row.
- **No change**: the same build again.
- **One line**: after changing the text one route returns.

| | Build | Linux first | No change | One line | macOS first | No change | One line |
|---|---|---:|---:|---:|---:|---:|---:|
| roxum | `--opt=dev` | 0.99 | 0.55 | 0.78 | 0.85 | 0.45 | 0.63 |
| roxum | `--opt=speed` | 4.13 | 3.60 | 3.82 | 3.34 | 2.98 | 3.13 |
| roxum | `--opt=size` | 3.74 | 3.50 | 3.74 | 2.99 | 2.65 | 2.82 |
| axum | debug | 8.54 | 0.03 | 0.65 | 9.21 | 0.06 | 0.46 |
| axum | release (LTO, one codegen unit) | 14.49 | 0.03 | 6.06 | 18.09 | 0.06 | 8.05 |
| axum | release, musl | 14.72 | 0.03 | 6.04 | — | — | — |
| Go | `go build` | 4.91 | 0.07 | 0.23 | 5.10 | 0.10 | 0.37 |
| roxum host | `zig build host` | 49.57 | 2.74 | — | 30.46 | 0.25 | — |

After a one-line change, an optimized roxum build took 0.39–0.63 times as long as
an axum release build; from nothing, 0.18–0.29 times. roxum spends about 3
seconds even when nothing changed: it repeats code generation and linking, where
Cargo and Go reuse their outputs.

Sizes in bytes, as built and after `strip`
([`bench/m13/sizes.py`](../bench/m13/sizes.py)). roxum's app is built against the
release platform, whose hosts are already stripped.

| | Build | Linux | stripped | Linking | macOS | stripped |
|---|---|---:|---:|---|---:|---:|
| roxum | `--opt=dev` | 2,222,752 | 2,014,000 | static | 1,248,240 | 1,200,104 |
| roxum | `--opt=speed` | 1,944,784 | 1,829,640 | static | 952,512 | 924,952 |
| roxum | `--opt=size` | 1,925,288 | 1,810,088 | static | 936,112 | 908,424 |
| axum | debug | 26,825,256 | 2,692,384 | glibc, dynamic | 6,188,656 | 3,331,256 |
| axum | release | 1,270,256 | 922,472 | glibc, dynamic | 1,101,792 | 867,840 |
| axum | release, musl | 1,368,816 | 987,440 | static | — | — |
| Go | `go build` | 7,217,872 | 4,864,472 | static | 7,168,114 | 6,814,376 |

On macOS all three link libSystem dynamically. A roxum app built against the
host from `zig build host`, which keeps debug information, is about 10.8 MB on
Linux before stripping.

Conditions:

- Linux: arm64 in Docker with 8 CPUs, one image per toolchain (roxum's from
  `tools/linux/test.sh`, `rust:1` with rustc 1.99.1, `golang:1.23` with Go
  1.23.12).
- macOS: Apple silicon, rustc 1.97.1 and Go 1.23.12. The load average was 2–3
  from other applications during the run.
  A first run, while a leftover process used half a CPU, was 16–64% slower
  on first builds; its medians are in `compile-macos-disturbed.txt`.
- Zig 0.16.0 for the host. Go builds with `CGO_ENABLED=0`.
- Raw results: [`bench/m13/results/`](../bench/m13/results/). The `sizes-*-release`
  files hold roxum's sizes against the release platform; the other `sizes-*`
  files, axum's and Go's, and roxum's against the development host.

## Limits of the November 6 measurements

- One-core and four-core budgets, and other times or hosts. These numbers come
  from one session on two cores.
- Go. It was left out of this session.
- Whether the load generator limits axum's rate. A capacity check at about
  210,000 requests/s found no limit, but axum ran faster than that here.
- Latency at fixed request rates below saturation, except for the 32 KiB echo.
- Dynamic JSON, middleware, streaming, files and database workloads.

## Reproducing

The workloads, acceptance rules and the fairness requirements are in
[the comparison protocol](../bench/m13/protocol.md). The two-host runner and
its server controller are in [remote.md](../bench/m13/remote.md), and the AWS
environment in [bench/m13/aws](../bench/m13/aws/README.md).
[The investigation guide](../bench/m13/investigation.md) explains the local
instruction counts and their limits.
