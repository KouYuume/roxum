#!/usr/bin/env python3
import copy
import json
import subprocess
import sys
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
CHECKER = ROOT / "tools/check-integration-manifest.py"
BASE = json.loads((ROOT / "integrations/compatibility.json").read_text())


def expect_failure(name, mutate, expected, *, refresh=False):
    manifest = copy.deepcopy(BASE)
    mutate(manifest)
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json") as stream:
        json.dump(manifest, stream)
        stream.flush()
        arguments = [sys.executable, str(CHECKER), "--manifest", stream.name]
        if refresh:
            arguments.append("--refresh")
            original = Path(stream.name).read_bytes()
        result = subprocess.run(
            arguments,
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        if refresh and Path(stream.name).read_bytes() != original:
            raise RuntimeError(f"{name}: failed refresh changed the manifest")
    if result.returncode == 0:
        raise RuntimeError(f"{name}: expected failure")
    if expected not in result.stderr:
        raise RuntimeError(f"{name}: missing {expected!r}: {result.stderr}")


def main():
    missing = "platform/*.missing-source"
    for refresh in (False, True):
        expect_failure(
            "one unmatched pattern alongside matching source patterns",
            lambda data: data["core"]["source_globs"].append(missing),
            missing,
            refresh=refresh,
        )
    expect_failure(
        "a source pattern matching only a directory",
        lambda data: data["core"]["source_globs"].append("platform/host"),
        "platform/host",
    )
    expect_failure(
        "empty source pattern list",
        lambda data: data["core"].update(source_globs=[]),
        "platform source globs matched no files",
    )
    integration = BASE["integrations"][0]
    expected = f"{integration['name']}: applications must be a nonempty list"
    for refresh in (False, True):
        expect_failure(
            "integration without an E2E application",
            lambda data: data["integrations"][0].update(applications=[]),
            expected,
            refresh=refresh,
        )
    expect_failure(
        "application paths supplied as object keys",
        lambda data: data["integrations"][0].update(applications=dict.fromkeys(integration["applications"])),
        expected,
    )
    # Use the next caret boundary so a release bump cannot turn a negative
    # fixture into a compatible version (docs/design/versioning.md).
    major, minor = map(int, BASE["integrations"][0]["platform_versions"][1:].split("."))
    upper_major, upper_minor = (0, minor + 1) if major == 0 else (major + 1, 0)
    outside_range = f"^{upper_major}.{upper_minor}"
    outside_version = f"{upper_major}.{upper_minor}.0"
    expect_failure(
        "platform outside the declared versions",
        lambda data: data["integrations"][0].update(platform_versions=outside_range),
        "does not declare platform",
    )
    expect_failure(
        "platform at the excluded upper caret boundary",
        lambda data: data["core"].update(version=outside_version),
        "does not declare platform",
    )
    expect_failure(
        "platform below the declared versions",
        lambda data: data["core"].update(version="0.0.9"),
        "does not declare platform",
    )
    expect_failure(
        "a range not in caret form",
        lambda data: data["integrations"][0].update(platform_versions="0.1"),
        "invalid platform_versions",
    )
    expect_failure(
        "an integration version that is not semver",
        lambda data: data["integrations"][0].update(version="1"),
        "invalid version",
    )
    expect_failure(
        "old platform digest",
        lambda data: data["integrations"][0].update(requires_platform_sha256="0" * 64),
        "old platform digest",
    )
    expect_failure(
        "stale E2E compatibility lock",
        lambda data: data["integrations"][0].update(compatibility_sha256="0" * 64),
        "compatibility lock is stale",
    )
    expect_failure(
        "application platform mismatch",
        lambda data: data["integrations"][0].update(
            applications=["tests/platform-package/identity/mismatched-root.roc"]
        ),
        "application platform mismatch",
    )
    expect_failure(
        "expanded size limit",
        lambda data: data["integrations"][0].update(max_unpacked_bytes=1),
        "exceeds unpacked size limit",
    )
    print("M9P-3 manifest failure matrix: PASS")


if __name__ == "__main__":
    main()
