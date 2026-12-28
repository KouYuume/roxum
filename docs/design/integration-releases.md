# Integration releases

Core and integrations ship as separate versioned artifacts. The core bundle contains the platform modules and target-specific host archives. An integration bundle contains its package root and modules. The compatibility manifest records which core was validated with each integration.

During development, `artifact.kind` is `local`, `location` names the repository platform root, and `content_sha256` hashes the source globs declared by the manifest (platform Roc modules, the TOML package, host Zig sources, and the pinned HTTP/2 dependency/build/license inputs). Declare `core.source_globs` as a nonempty array of nonempty strings. Each source glob must match at least one file. Overlapping globs count a file once. Even private helper or comment changes invalidate this conservative source lock. For a published artifact, use `kind = url`, an HTTPS bundle location, and the SHA-256 of the distributed archive. Keep published manifests immutable with their release assets.

Each integration entry records its version, package root, supported `platform_versions`, validated platform digest, one or more positive E2E applications, verification script, compatibility digest, and maximum expanded package size. The compatibility digest includes package and E2E inputs.

List dependencies outside the integration package and application files in
`compatibility_files`. For example, the HTTP client tests embed a TOML file and
generate TLS certificates with a shell script. The gRPC tests use the Protobuf
generator and wire package. These inputs affect the digest but do not count
toward the integration package size.

`tools/check-integration-coverage.py` checks the repository-relative Python
and shell scripts named in each application's `checks` and `verify` commands
in `tools/check.py`. List their external inputs explicitly, including negative
fixtures and the modules those fixtures import. The coverage check does not
follow imports or nested commands.

Set `max_unpacked_bytes` to a positive integer. Both the manifest checker
and release packager accept a package whose expanded size equals the limit.
Each integration name must be unique. Two entries cannot use the same package root file, even through different paths.

After changing relevant sources, run:

```sh
python3 tools/check-integration-manifest.py --refresh
zig build test-m9p1
zig build test-m9p2
zig build test-m9p3
```

Also run the affected integration E2E tests; refreshing hashes is not compatibility validation. The manifest gate rejects stale digests, unsupported core versions, mismatched platform roots, oversized packages, and malformed artifact metadata. The compiler identity gate independently validates the actual dependency graph.

See [versioning](versioning.md) for compatibility policy. Release tooling builds the platform and integration bundles together and records URLs, versions, and hashes in release metadata. Before publishing, the bundle build checks the core version, the complete set of official integrations, their compatibility ranges and versions, and the artifact hashes against the files on disk. It also checks that each official integration archive matches its package sources after substituting the platform URL, including the expanded byte count.

`zig build test-m13a` builds and runs a release-bundle consumer on all three Roc
backends. Its gRPC check uses dev and speed builds to verify all four RPC forms
over cleartext HTTP/2 and direct TLS. See the [distribution guide](../../integrations/roxum-grpc/DISTRIBUTION.md#release-compatibility-and-verification)
for the artifact and generated-service checks.
