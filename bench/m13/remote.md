# Two-host runner

`remote.py` runs on the load-generator host. HTTP traffic goes directly to the
server IPv4 address. Start, snapshot, and stop commands are administrative
transports; they must not proxy the HTTP traffic. Results remain labeled
`remote-diagnostic` until the environment, generator headroom, provenance, and
A/A controls have been verified. No AWS resources are created by these scripts.

## Server preparation

All three comparison binaries use the same startup contract:

- No `benchmark-remote` file in the working directory: loopback, ephemeral port.
- File containing exactly `enabled\n`: `0.0.0.0:8080`.
- Any other content or read error: startup failure.

Create a dedicated working directory, owned by the benchmark service user, with
that file. Only enable this mode on the isolated benchmark network. Build with
`build.sh linux-native` and retain the matching build manifests.

`linux_server.py` requires Linux, systemd, cgroup v2, and root for service control.
The application itself runs as the configured unprivileged user. Reserve the
unit `roxum-http-benchmark.service` exclusively for this experiment; do not run
multiple controllers concurrently. Each trial starts a fresh service, with
whole-cgroup CPU and memory limits, no swap, and a ten-minute lifetime limit.
The duration plus warmup and control overhead must fit within that limit.

Example server configuration (`/opt/roxum-bench/roxum.json`):

```json
{
  "executable": "/opt/roxum/bench/m13/out/linux-native/roxum",
  "working_directory": "/opt/roxum-bench/work",
  "user": "bench",
  "cpus": "2-3",
  "memory_bytes": 4294967296
}
```

Create equivalent configs for axum and Go, changing only `executable`. Determine
CPU IDs from `lscpu -e` first: two hardware threads are not necessarily two
physical cores. Run single-core and multicore experiments separately.

The controller protocol is:

```sh
sudo python3 /opt/roxum/bench/m13/linux_server.py start /opt/roxum-bench/roxum.json
sudo python3 /opt/roxum/bench/m13/linux_server.py snapshot
sudo python3 /opt/roxum/bench/m13/linux_server.py stop
```

Each command emits one JSON object. Start includes binary provenance. Snapshots
include effective CPU/memory limits, CPU usage/throttling, memory usage and OOM
counters. Stop terminates the entire cgroup and returns invocation-specific logs.
The controller records `MemoryPeak` when systemd provides it and
`cgroup["memory.peak"]` when the service's cgroup exposes that counter.
The latter covers the service lifetime through the snapshot, including warmup.
Keep missing peaks explicit and report the final `memory.current` separately.

## Client experiment

Supply an administrative transport executable that accepts the controller action
and optional config path, invokes it on the server, waits for completion, and
returns its JSON stdout unchanged. Transport failures must return a nonzero exit
status. A transport must finish within 300 seconds or the trial fails.
The SSM transport below uses the AWS API for administration; the VPC does not
allow SSH. Do not add SSH ingress just to use this runner.

Example `experiment.json`, using a transport named `bench-server-control`:

```json
{
  "host": "10.77.0.10",
  "port": 8080,
  "budget": {"cpus": "2-3", "memory_bytes": 4294967296},
  "snapshot": ["bench-server-control", "snapshot"],
  "stop": ["bench-server-control", "stop"],
  "candidates": [
    {"name": "roxum", "start": ["bench-server-control", "start", "/opt/roxum-bench/roxum.json"]},
    {"name": "axum", "start": ["bench-server-control", "start", "/opt/roxum-bench/axum.json"]},
    {"name": "go", "start": ["bench-server-control", "start", "/opt/roxum-bench/go.json"]}
  ]
}
```

```sh
python3 bench/m13/remote.py experiment.json results.json --runs 6
```

The runner rotates order, waits for the response contract, warms up, captures
resource counters before and after load, validates the response again, and stops
the server in cleanup. Mismatched limits, OOM events, HTTP/load errors, and cleanup
failures invalidate the trial. Cleanup failure stops the experiment. Raw control
and load output are retained; existing result files are never overwritten.

A/A controls use a fourth candidate referencing the same binary and eight
repetitions. `comparison_valid` only reports trial acceptance, not environmental
fairness. Fixed-rate latency sweeps,
Linux host verification and analysis of the recorded generator counters remain prerequisites
for publishing results. Local unit tests do not validate systemd behavior.

See the [systemd-run documentation](https://www.freedesktop.org/software/systemd/man/latest/systemd-run.html)
for transient service lifecycle behavior.

## SSM transport

`ssm_control.py` implements the administrative transport. Example invocation:

```sh
python3 bench/m13/ssm_control.py --profile <your AWS CLI profile> --region ap-northeast-1 \
  --instance i-REPLACE_WITH_SERVER_ID snapshot
```

In `experiment.json`, replace each `bench-server-control` prefix with this argv
prefix and append the action/config arguments. Alternatively, install a wrapper
that invokes it with these fixed options and forwards `"$@"`.

The client instance uses its dedicated instance role; do not copy workstation
access keys to EC2. On that host, an AWS CLI profile with the name passed as `--profile`, containing
only the region, can use the normal EC2 instance-metadata credential provider.
This is a different principal from the workstation's profile of the same name.
Verify the intended role identity during host preparation before running trials.
The Terraform client role may send `AWS-RunShellScript` only to the benchmark
server. GetCommandInvocation/CancelCommand are granted for the configured region.
The server role does not receive command-execution permissions.

Each SSM call records its command ID on stderr. The adapter handles eventual
consistency and nonterminal states, rejects failed executions, and retrieves
compressed controller output in chunks with a SHA-256 integrity check. This
avoids treating SSM's truncated stdout as complete build metadata or logs.
Per-call remote temporary files are removed after retrieval; cleanup failures
are reported. No S3 bucket or SSH connection is required. A stalled or interrupted
controller can still leave a service running until cleanup or its lifetime limit;
inspect the reserved service before restarting an interrupted experiment.

The transport is tested with local fake responses, including outputs larger than
SSM's stdout limit. An EC2 smoke test covering all six workloads also verified client-role IAM
authorization, SSM delivery, service lifecycle, effective cgroup limits, and
response checks for all three candidates. This does not establish generator
headroom or validate a comparative measurement.
See [GetCommandInvocation](https://docs.aws.amazon.com/cli/latest/reference/ssm/get-command-invocation.html)
and [SendCommand](https://docs.aws.amazon.com/cli/latest/reference/ssm/send-command.html).

## Native toolchain lock

After selecting and installing the Linux toolchains, freeze the experiment once:

```sh
python3 bench/m13/toolchain_lock.py freeze /opt/roxum-bench/toolchain-lock.json
BENCH_TOOLCHAIN_LOCK=/opt/roxum-bench/toolchain-lock.json bash bench/m13/build.sh linux-native
```

The lock records all five tool versions, architecture and relevant build flags.
Freeze refuses to overwrite a lock. Native Linux builds require this lock and
check it before and after building; the manifest embeds it. Keep the same lock
for every baseline/candidate build. This checks tool identity but does not install
compilers or make the complete native system hermetic.

## Generator counters

Load records include client monotonic timestamps for process spawning, output
collection, and JSON parsing. Client samples retain collection start/end bounds
in that same clock domain; administrative calls also retain their client-side
bounds. Server snapshots use a separate server monotonic clock. Do not subtract
timestamps across hosts. oha does not expose active-traffic/drain/output phase
boundaries in its JSON, so those traffic timestamps remain explicitly unknown.
The recorded subprocess interval is not an exact traffic interval. This timing
metadata collection and ordering were verified in an EC2 smoke test with roxum,
axum, and Go at 1,000 requests/second. That smoke test does not establish generator
headroom at saturation or resolve the unknown traffic boundaries.

The client records `/proc/stat`, load average, memory, network interface counters,
and TCP/IP counters during measured HTTP load, excluding SSM calls. Review per-CPU
utilization as well as totals, network throughput/drops, retransmissions, and EC2
network/packet allowance metrics. At least two snapshots are needed for deltas;
missing telemetry is marked invalid separately from HTTP acceptance. Raw counters
are retained without an automatic assertion of sufficient generator headroom.
The client sampler and server controller also capture optional ENA allowance
counters with `ethtool` before and after load. Missing tools or unsupported
interfaces remain explicit telemetry errors, independent of HTTP acceptance.
EC2 smoke tests verified collection for plaintext and large-body workloads.
Fixed-rate execution is available with `--rate`; remote rate sweeps and
generator-headroom validation remain necessary before latency comparisons.

## Offline diagnostic analysis

```sh
python3 bench/m13/analyze_remote.py results.json analysis.json
```

The analyzer retains per-trial latency values and reports throughput repetitions,
median, and range only when the entire experiment passed its trial gates. It
calculates per-interval CPU utilization (excluding double-counted guest time),
steal time, interface rates/errors/drops, and TCP retransmission deltas. Counter
resets, topology changes, and insufficient samples remain explicit errors.
It never certifies generator headroom. Inspect individual CPUs and intervals;
a low host-wide average can hide one saturated CPU.

For older runner results without per-trial ENA counters, also retain
`ethtool -S <interface>` before and after the experiment on both hosts. Check deltas of bandwidth, PPS, connection-tracking, and link-local
allowance-exceeded counters. Zero deltas rule out those reported limit events,
not all possible generator bottlenecks. See the
[AWS ENA metrics definitions](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/monitoring-network-performance-ena.html).

An average offered rate below the link's capacity does not exclude short bursts
that trigger bandwidth shaping. AWS documents this distinction in
[instance bandwidth monitoring](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/ec2-instance-network-bandwidth.html).
Do not waive nonzero allowance counters merely because the requested arrival
rate was achieved. Test packet pacing separately, retaining the original failed
experiment. A changed queue discipline defines a different network environment:
record its configuration and drop counters on both hosts, apply it consistently
to every candidate, and restore the original configuration after testing.

For a completed A/A experiment, add `--aa axum axum-control`. The analyzer
requires identical binary hashes and service configurations, matching repetition
IDs, and an accepted experiment. It reports the control's median difference and
both ranges; these describe observed variation rather than statistical
significance.

## Enforce a frozen measurement

Include `measurement` in the experiment configuration to reject omitted scenario
filters or changed durations before any server starts:

```json
"measurement": {
  "scenarios": ["plaintext"],
  "runs": 8,
  "seconds": 30,
  "warmup_seconds": 5
}
```

The CLI must match these fields exactly. Scenario order follows the workload
order in `run.py`. Use this guard for recorded experiments; configurations without
it remain available for exploratory diagnostics.

## 0.6 saturation pilot

Prepare the server working directory with the remote marker and the
[64 KiB fixture](protocol.md#06-workloads). Verify the platform sources and
compiler pin against `v0.5.0` and use the benchmark apps from the same
revision on both hosts. Retain the native build manifests and the load tool
version and hash.

Prepare two experiment files following the server and client examples above.
Use one logical CPU per physical core (check socket and core IDs in
`lscpu -e`), first one core, then the same core plus a second. Give each
service 4 GiB and zero swap. Within each budget, configure three labels:
`roxum`, `axum`, and `axum-control`. Both axum labels start the exact same
service configuration and binary. Set the frozen `measurement` in each file to:

```json
{
  "scenarios": ["routing", "dynamic-json", "file-64k"],
  "runs": 6,
  "seconds": 30,
  "warmup_seconds": 5
}
```

On the generator, run from the repository root with a fresh output directory.
These two experiments collect six repetitions per label and workload. Keep the
pilot data separate from confirmation trials.

```sh
(
set -e
mkdir pilot-results
for budget in one-core two-core; do
    python3 bench/m13/remote.py "$budget.json" "pilot-results/$budget.json" \
        --scenario routing --scenario dynamic-json --scenario file-64k \
        --runs 6 --seconds 30 --warmup-seconds 5
    python3 bench/m13/analyze_remote.py "pilot-results/$budget.json" \
        "pilot-results/$budget-analysis.json" --aa axum axum-control
done
)
```

Inspect each trial's HTTP acceptance, generator CPU samples, A/A variation,
and both hosts' network allowance deltas. Repeat a separate capacity check
at the fastest observed rate with more generator CPU and equal server budget
and concurrency. Keep a network-limited file result as evidence and repeat
in an environment with headroom before using it to select a rate.

For each eligible workload and budget, take the smaller of the roxum and axum
median requests/s, multiply by 0.70, and round down to a whole request/s.
Freeze that rate in a separate single-scenario experiment file and pass it
to `--rate`. Use the pilot's paired log ratios and A/A variation to choose
the confirmation repetition count and maximum budget in advance. Preserve all
six workload/budget decisions and the raw inputs behind them.

## Fixed-rate latency measurements

Pass `--rate <requests-per-second>` to send the same global rate to each
candidate. The runner passes oha's `-q` and `--latency-correction`, including
during warmup, and records the actual command. Include the identical `rate` in
the frozen `measurement` object. Each rate is a separate experiment.

`offered_load.target_met` requires completed throughput to reach at least 99%
of the configured rate. This fixed threshold is separate from HTTP acceptance;
missing the target can indicate either server or generator saturation. It does
not certify generator headroom. Review raw latency, CPU, network counters and
errors at every rate, including unsuccessful rates.

To investigate a variable corrected p99, repeat the identical binary with
oha 1.16.0 and a fresh SQLite file per measured trial (`--db-url`). Keep the
rate, connection count, correction and warmup unchanged. For each successful
request, split the corrected duration using three timestamps on the client:

| Interval | SQLite expression |
|---|---|
| Rate token emitted to recorded request start | `start - start_latency_correction` |
| Recorded request start to completion | `end - start` |
| Corrected duration | `end - start_latency_correction` |

For timed HTTP/1.1 runs, oha timestamps the token when the rate producer wakes
and emits it. Its first-byte metric starts at the recorded request start.
Validate the HTTP and rate gates, match the database row count to completed
requests, then inspect the two intervals **on the same requests** at or above
the corrected p99. Separate phase percentiles do not add up. Each warmup and
measurement starts a fresh oha process and connection pool. SQLite export
runs after oha calculates its results and extends the outer process and
telemetry window. See the pinned [HTTP client](https://github.com/hatoo/oha/blob/v1.16.0/src/client.rs),
[reported statistics](https://github.com/hatoo/oha/blob/v1.16.0/src/result_data.rs)
and [database writer](https://github.com/hatoo/oha/blob/v1.16.0/src/db.rs).

For a steady-state control, keep the same oha process and HTTP/1.1 pool across
both phases. In the 35-second routing diagnostic, group requests by rate-token
time relative to process timing start: tokens before 5 seconds belong to startup
and the rest to the 30-second measurement. A request crossing the boundary
stays with its token. Report each phase's count and corrected p99. Recompute
the whole-run count and p99 from all records and check both against oha's
output. Count new connections during measurement. The runner's separate warmup starts another pool.

An interrupted load generator is killed and reaped, its partial output is
retained, and the remote runner saves the interrupted trial after stopping the
server. The experiment exits with status 130 rather than reporting success.

## Combined user-space candidate

Compare the committed user-space changes with the candidate measured on
December 2. Reconstruct the latter from `bc4b505` plus the archived
`reports/dec2-native.103315/cand.patch` (SHA-256
`9cc605454f7de04ba57af82a16fefd03694c0fdc331be8017913fccc19e998ec`).
Applying only that patch gives Git tree `b1295dffefc271803e783ec959029ebb8cb627a9`.
Use one harness, toolchain and workload revision for all labels. Record the
clean candidate commit, patch and binary hashes, build manifests and actual
stage configurations before collecting comparative data.

Use the December 2 host budgets, connection count and frozen rates. Run
one-core saturation, one-core fixed rate, two-core saturation and two-core
fixed rate, each with routing followed by dynamic JSON. Rotate baseline,
candidate, axum and axum-control one position per block for eight blocks.
Both axum labels use the same executable and settings. This gives each label
each position twice and yields 256 comparison trials. Use 5 s external
warmup, 30 s saturation or one uninterrupted 35 s corrected fixed-rate run
with the first 5 s separated by token timestamp. Keep the earlier rates
(79,175 and 72,854 on one core, 146,830 and 135,308 on two).

Require the protocol response and capacity checks, zero transport errors,
at least 99% delivery at fixed rate in each phase, 64 startup connections
and zero steady reconnects. Verify both hosts expose ENA counters before the
first trial and retain their per-trial deltas. Keep all failures and raw data.
Use within-block log ratios and a two-sided 95% t interval (7 degrees of
freedom). Report absolute values for every label. Require the corresponding
A/A interval within [0.95, 1.05] for a ratio decision and within ±1 MiB
for memory differences. Report a new/previous saturation improvement only
when its lower bound exceeds both 1 and the upper bound of the A/A throughput ratio (axum-control/axum).
Against axum require throughput lower bound ≥0.95 and steady p99 upper bound
≤1.05. Against the previous candidate require upper bounds ≤1.05 for
steady p99 and CPU/response and ≤1 MiB for the paired peak cgroup memory
difference. Leave an inconclusive cell open. Judge each workload and budget
separately. Confirm file-serving regressions on a network-capable pair before
release. This experiment measures the combined candidate only.

The December 2 progress log records 76 minutes for 72 saturation trials and
109 minutes for 96 fixed-rate trials, plus about 15 minutes outside the
stages. Scaling the two stages separately to 128 trials each gives roughly
4 h 55 min including that overhead, before any additional capacity checks,
builds or recovery. At November 4 list rates that is about USD 6.75 including
80 GiB gp3. The earlier 4 h 45 min destroy deadline is too short. Before any
launch, refresh prices and the actual plan, price the headroom checks and
result retrieval, and obtain approval for the elapsed-time budget. A proposed
6 h destroy deadline and 6 h 15 min instance stop fallback cost about USD
8.56 at the historical rates for 6 h 15 min, excluding transfer and tax.
Allow time for result retrieval before the destroy deadline and verify
destruction including volumes. A watchdog cannot guarantee a billing cap.
