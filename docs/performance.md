# HTTP performance

On two physical cores, roxum matched or exceeded axum’s throughput on the routing and dynamic JSON benchmarks. On one core, axum served more requests per second on both. The latency measurements did not establish that roxum was within 5% of axum on either workload at either core count.

## Routing and dynamic JSON

Measured on December 3, 2026, with roxum at `2d29678`. The routing handler selected one of 100 routes and returned its path parameter. The dynamic JSON handler serialized a path parameter and a request header supplied through middleware. Both servers ran on native x86-64 Linux with the same core count, 4 GiB of memory and 64 HTTP/1.1 connections from a separate load generator.

| Workload | Cores | roxum req/s | axum req/s | Load for latency test (req/s) | roxum p99 (ms) | axum p99 (ms) |
|---|---:|---:|---:|---:|---:|---:|
| Routing | 1 | 157,485 | 184,873 | 79,175 | 1.12 | 0.96 |
| Dynamic JSON | 1 | 142,503 | 156,387 | 72,854 | 1.14 | 1.06 |
| Routing | 2 | 268,988 | 264,763 | 146,830 | 2.72 | 2.48 |
| Dynamic JSON | 2 | 247,367 | 228,110 | 135,308 | 2.04 | 1.95 |

Throughput is the median rate at saturation over eight repetitions. Latency was measured separately at the same fixed request rate for both servers. For each run, p99 is the time within which 99% of steady-state requests completed. The table gives the median of those eight p99 values. For two-core routing, repeated runs of the same axum binary varied too much to resolve a 5% latency difference.

These figures describe the tested revision. HTTP timeout handling changed afterward. Native throughput and latency for the revised host have yet to be measured.

## Serving a 64 KiB file

A separate December 1 comparison used an earlier roxum build and a warmed filesystem cache. With one core, roxum served **23,841 files/s** and axum **21,048 files/s**. With two cores they served **29,828** and **27,606 files/s**, respectively. At a fixed 19,324 requests/s on two cores, median p99 was **1.65 ms** for roxum and **1.84 ms** for axum. File-serving performance on later builds remains unverified.

## Build time

For the small benchmark app on arm64 Linux, a first optimized build took **4.13 s** with roxum 0.1.0 and **14.49 s** with axum in release mode. After a one-line change, the builds took **3.82 s** and **6.06 s**, respectively. These November 6 measurements used three runs and a prebuilt roxum platform host. [Build measurements](../bench/m13/results/)

The [HTTP comparison protocol](../bench/m13/protocol.md) describes the workloads and acceptance criteria. The [two-host procedure](../bench/m13/remote.md) describes how to reproduce the throughput and latency tests.
