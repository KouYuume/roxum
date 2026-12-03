# 0.6 security, memory safety and code review

Use local builds, loopback services and the supported Linux checks. Pause AWS measurements for December 2026. Track performance separately under the [existing release criteria](performance-0.6.md). A budget pause supplies no evidence about performance.

Review findings, verification results and remaining coverage are recorded in the [review status](hardening-0.6-status.md).

## 1. Establish the baseline and coverage

Record the commit, pinned Roc and Zig versions, OS, backend, allocator and baseline check results. Review the delta since the last release first, then the reachable unchanged code it depends on. Inventory the remaining host, platform, integrations, libraries, examples, build tools and release workflows. For each subsystem record the entry points, contracts, reviewer, evidence, outstanding questions and disposition. Record exclusions with a reason. Use the [ownership](../design/execution-model.md), [I/O](../design/io-execution.md) and [public API](../design/public-api-layout.md) contracts as references.

## 2. Review security boundaries

| Surface | Review question | Acceptance evidence |
|---|---|---|
| HTTP/1, HTTP/2, proxy handling, gRPC and Protobuf | Do parsing, routing and forwarding agree on message boundaries, header semantics and limits? | Trace each input to its consumer. Check the documented acceptance and rejection boundaries using the parser, wire and integration suites. |
| Streaming, compression and admission | Are bytes, pending work and concurrent streams bounded for the documented scope? When is capacity returned? | Map each limit to enforcement and release. Exercise adjacent valid and rejected sizes, completion, cancellation and shutdown. |
| Files, secrets, logs, TLS and admin interfaces | Who can select a resource, read its contents or observe sensitive data? Are trust and configuration defaults enforced? | Review path resolution, trust settings, redaction and error responses against the guides. Use temporary files and synthetic secrets in local contract checks. |
| Dependencies and release tooling | Which pinned components reach shipped artifacts? How are downloaded inputs verified and publish credentials scoped? | Compare shipped versions and features with upstream advisories at review time. Inspect hashes, workflow permissions and package manifests. Record applicability per advisory. |

## 3. Trace memory ownership and cleanup

Start with allocator, ABI bridge, effect handles and scheduler. Follow borrowed and owned buffers through request, connection, stream and worker lifetimes, including Zig/C boundaries. Record who allocates, retains, transfers and releases each resource, and the last point at which a callback may access it.

For each distinct cleanup path cover success, partial initialization, allocation or I/O failure, disconnect, timeout, cancellation and shutdown where applicable. Inspect completion racing with cancellation and queued work outliving its request. Check alignment, integer bounds, reference counts, double release, stale access and leaks. Use deterministic local tests with controlled completion or allocation failure where existing tests miss a path. Check resource counts after quiescence across repeated requests and both allocator modes. RSS alone cannot establish a leak. Check the affected runtime backends and Linux-specific paths.

## 4. Remove proven dead logic and simplify duplication

Inventory unused declarations, unreachable branches, obsolete switches, duplicated decisions and wrappers that only forward arguments. Trace candidates from build targets, exports, generated glue, Roc module exposure, integration packages, examples and supported configurations. A text search with zero callers only nominates a candidate. Record the reachability evidence or the reason for retention.

Delete private code once its lack of callers is established. Consolidate repeated decisions when input domains, error handling, effect order and ownership agree. Keep a focused before/after contract check for each behavioral boundary. Route public removals through compatibility review and edit generators at their source. Keep cleanup patches separate from defect fixes.

## 5. Triage, verify and decide

- Record each finding with location, violated contract, affected configurations, impact, evidence, priority, fix and verification status. Distinguish suspected issues from confirmed defects. Keep sensitive findings private until coordinated disclosure.
- Prioritize reachable security violations, memory corruption and unbounded resource loss. Resolve these before release. Investigate high-impact uncertainties before sign-off. For lesser residual risks record the rationale, owner and follow-up condition.
- For each fix, capture the failing contract in a focused regression check where feasible, then run the affected group with `python3 tools/check.py --only <step-name>`. Use `--list` to locate groups such as `test-admission`, `test-file-secret`, `test-grpc-streaming`, `test-http2-wire`, `test-abi`, `fuzz` and `fuzz-protobuf`. Preserve seeds and failures.
- For ABI changes regenerate glue and verify it with `bash tools/regen-glue.sh --check`. Rebuild sources and archives together. Follow the [toolchain matrix](../toolchain.md) and [full-check workflow](../../.github/workflows/full-checks.yml) for ownership, ABI and execution changes. Serialize builds sharing host output.
- Close the review when every inventory row has evidence or an explicit exclusion, blocking findings are resolved, and the release candidate commit passes `python3 tools/check.py` with `ROC_SRC` set plus the applicable Linux checks. Record failures and unverified configurations. Decide the performance gate separately before declaring 0.6 ready.
