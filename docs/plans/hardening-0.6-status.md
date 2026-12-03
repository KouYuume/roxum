# 0.6 hardening review status

## Baseline on December 4, 2026

Reviewed by Codex against develop commit `3637c3e8`, starting from release
`v0.5.0` (`5b58b047`). The merged tree `cba4625e4e05` matches the tree
that passed all 665 release-check jobs on arm64mac with Roc 0.1.0-RC2 and
Zig 0.17.1. This baseline predates the changes below. The runner selects
speed, dev and interpreter and arena and tracking where configured.
Use `git diff --name-only v0.5.0 3637c3e8` to reproduce the change inventory.

## Findings and verification

| Area | Evidence and disposition |
|---|---|
| Python dependencies | On December 4, the ten open Dependabot alerts cover five advisories. Both the gRPC example and unary test pin setuptools (GHSA-xmj3-9gf7-h52w, GHSA-h35f-9h28-mq5c, GHSA-5rjg-fvgr-3xxf). The HTTP/2 test and transport spike each pin h2 (GHSA-6hr6-w5qg-qmwg) and hpack (GHSA-8v8h-hg4w-mvq2). Updated all four manifests to hashed wheels for setuptools 84.1.0, h2 4.4.1 and hpack 4.2.0 as applicable. In a fresh CPython 3.10.21 environment on arm64mac, the example and wire manifests installed together with hashes enforced. pip check, service stub generation and importing the generated client passed. The distributed gRPC example installs Python tooling on developer machines. The Roc server runs independently. |
| Interoperability | On arm64mac, the HTTP/2 wire, gRPC unary and gRPC example check groups passed. The spike's independent client passed its multiplexing and disconnect checks after rebuilding the spike from this tree. On Linux arm64 a fresh virtual environment accepted the hashed wheels, imported the HTTP/2 client and ran the Python gRPC compiler. |
| Request ownership | Traced the new direct heap pointer in ArenaEnvironment.hostAllocator and streamHostAllocator to HostAllocator allocation and deallocation. The stream allocator uses the detached heap after adoption, and releaseStream deinitializes that heap. Decoder-owned frees take the decoder allocator path. The 36 tests rooted at platform/host/allocator/arena.zig passed on Darwin arm64 and Linux arm64, including reset, stream detach, worker clone, alignment and budget recovery. Concurrent scheduler completion and cancellation remain open. |
| Host cleanup | The changed host files contain one public Zig function name that occurs just once across tracked Zig files, beginStreamStep. Checked the entire repository for the name and traced the internal request_debug imports. HTTP/1 uses beginRequest with deferred endRequest, and the server handles the HTTP/2 request label. The function is neither a hosted ABI export nor a Roc API. Removed it and verified the debug/crash log contract with `python3 tools/check.py --only test-m9b-4` on arm64mac. This search covers named functions only. |

## Integration and distribution checks

Removing the unused host helper changed the local core source digest. Three of
the four dependency manifests are also inputs to the gRPC compatibility digest.
Regenerated the local manifest and verified the platform and all 13 integration
entries. On arm64mac, the package identity, manifest and release-bundle checks
(`test-m9p1`, `test-m9p2`, `test-m9p3`, `test-m13a`) passed. The release
check installed the pinned clients in fresh environments and exercised the
packaged TLS listener and distributed gRPC service.

Followed the shared requirements through direct installs and the HTTP/2
listener setup script. The additional groups `test-http2-roc`,
`test-http2-listener`, `test-grpc-wire`, `test-grpc-streaming`, `test-files`,
`test-sse-subscription` and `test-inbound-tls` passed on arm64mac.

## Remaining coverage

| Entry points | Contract and next evidence |
|---|---|
| HTTP/1 parser, framing, authority and response encoder | Trace the changed parsing and serialization paths through the connection and proxy-header consumer. Record acceptance and rejection at field and message boundaries. |
| Event loop, scheduler, request bridge and streaming handles | Follow acquisition through normal release, timeout, cancellation and worker shutdown. Check suspended and detached ownership on affected backends. |
| HTTP/2 listener, compression, files, secrets, admin, logs and TLS | Trace admission, scope and resource return through handlers. Check configuration defaults and error responses against the guides. |
| Roc platform modules, integrations, supporting libraries and examples | Review public routes, helper reachability, input and error contracts. Establish which examples, published packages and generated entry points rely on each cleanup candidate. |
| Native dependencies, build tools and release workflows | Inventory the shipped versions, advisory applicability, archive verification and publishing permissions. The Python manifest review covers only the four changed manifests. |
| Release candidate | Record remaining findings and exclusions. Run the full checks on the candidate tree and applicable Linux checks before sign-off under the [hardening plan](hardening-0.6.md). |
