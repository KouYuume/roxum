#!/usr/bin/env python3
import copy
import json
import runpy
import subprocess
import sys
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
CHECKER = ROOT / "tools/check-integration-manifest.py"
BASE = json.loads((ROOT / "integrations/compatibility.json").read_text())


def run_manifest(manifest, *, refresh=False):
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
        if refresh and result.returncode and Path(stream.name).read_bytes() != original:
            raise RuntimeError("failed refresh changed the manifest")
    return result


def expect_failure(name, mutate, expected, *, refresh=False):
    manifest = copy.deepcopy(BASE)
    mutate(manifest)
    expect_invalid(name, manifest, expected, refresh=refresh)


def expect_invalid(name, manifest, expected, *, refresh):
    result = run_manifest(manifest, refresh=refresh)
    if result.returncode == 0:
        raise RuntimeError(f"{name}: expected failure")
    if expected not in result.stderr:
        raise RuntimeError(f"{name}: missing {expected!r}: {result.stderr}")


def check_script_coverage():
    sys.path.insert(0, str(ROOT / "tools"))
    coverage = runpy.run_path(str(ROOT / "tools/check-integration-coverage.py"))
    runner = coverage["load_runner"]()
    # A refreshed digest alone cannot reveal that a script was left out.
    for name, path in (
        ("roxum-platform-spike", "tests/platform-package/checks.sh"),
        ("roxum-sse", "integrations/roxum-sse/example/checks.sh"),
        ("roxum-http-client", "tests/http-client/variant.sh"),
        ("roxum-grpc", "tests/grpc-streaming/verify.py"),
    ):
        entries = copy.deepcopy(BASE["integrations"])
        entry = next(item for item in entries if item["name"] == name)
        entry["compatibility_files"].remove(path)
        problems = list(coverage["application_problems"](entries, runner))
        if problems != [f"{name}: missing verification script in compatibility_files: {path}"]:
            raise RuntimeError(f"unexpected coverage result without {path}: {problems}")

    # The same external verifier can be reached through the package directory.
    sse = next(test for test in runner.TESTS if test.name == "test-m9p4")
    verifier = "integrations/roxum-sse/example/verify.py"
    sse.verify[sse.verify.index(verifier)] = "integrations/roxum-sse/package/../example/verify.py"
    entry = copy.deepcopy(next(item for item in BASE["integrations"] if item["name"] == "roxum-sse"))
    entry["compatibility_files"].remove(verifier)
    problems = list(coverage["application_problems"]([entry], runner))
    if len(problems) != 1 or "verify.py" not in problems[0]:
        raise RuntimeError(f"missing verifier through package directory: {problems}")
    entry["compatibility_files"].append("./" + verifier)
    problems = list(coverage["application_problems"]([entry], runner))
    if problems:
        raise RuntimeError(f"equivalent verifier paths rejected: {problems}")


def main():
    check_script_coverage()
    for refresh in (False, True):
        for version in (1, 3, 2.0, "2"):
            expect_invalid(
                f"unsupported schema {version!r}", {"schema_version": version},
                "unsupported integration manifest schema", refresh=refresh,
            )
        expect_invalid("missing schema", {}, "unsupported integration manifest schema", refresh=refresh)
        expect_invalid("array manifest", [], "integration manifest must be an object", refresh=refresh)

    official = next(entry for entry in BASE["integrations"] if entry["package_root"].startswith("integrations/"))
    alias = official["name"] + "-alias"
    package_root = Path(official["package_root"])
    alternate_path = package_root.parent / ".." / package_root.parent.name / package_root.name
    with tempfile.TemporaryDirectory() as directory:
        link = Path(directory) / "alias.roc"
        link.symlink_to(ROOT / package_root)
        loop = Path(directory) / "loop"
        loop.symlink_to(loop)
        paths = [package_root, alternate_path, link]
        case_alias = package_root.with_name(package_root.name.upper())
        if (ROOT / case_alias).exists() and (ROOT / case_alias).samefile(ROOT / package_root):
            paths.append(case_alias)
        for refresh in (False, True):
            for path in paths:
                expect_failure(
                    f"two names for the same package root via {path}",
                    lambda data: data["integrations"].append({**official, "name": alias, "package_root": str(path)}),
                    f"duplicate package root for {official['name']} and {alias}",
                    refresh=refresh,
                )
            expect_failure(
                "package root symlink loop",
                lambda data: data["integrations"][0].update(package_root=str(loop)),
                "integration manifest invalid:",
                refresh=refresh,
            )
    for refresh in (False, True):
        expect_failure(
            "duplicate integration name",
            lambda data: data["integrations"][1].update(name=data["integrations"][0]["name"]),
            f"duplicate integration name: {BASE['integrations'][0]['name']}",
            refresh=refresh,
        )
    missing = "platform/*.missing-source"
    for refresh in (False, True):
        for patterns in ([], "*", dict.fromkeys(BASE["core"]["source_globs"])):
            expect_failure(
                "invalid source pattern list",
                lambda data: data["core"].update(source_globs=patterns),
                "core.source_globs must be a nonempty list",
                refresh=refresh,
            )
        for pattern in ("", 1):
            expect_failure(
                f"invalid source pattern {pattern!r}",
                lambda data: data["core"]["source_globs"].append(pattern),
                "each core.source_globs pattern must be a nonempty string",
                refresh=refresh,
            )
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
    for suffix in ("rc..2", ".rc", "rc.", "rc.01", "."):
        for refresh in (False, True):
            expect_failure(
                f"invalid prerelease {suffix}",
                lambda data: data["core"].update(version=BASE["core"]["version"].split("-")[0] + "-" + suffix),
                "invalid version", refresh=refresh,
            )
    for version in ("00.5.0", "0.05.0", "0.5.00", "０.５.０", "0.5.0\n"):
        expect_failure(
            f"noncanonical version {version}",
            lambda data: data["integrations"][0].update(version=version),
            "invalid version",
        )
    expect_failure(
        "trailing newline in a caret range",
        lambda data: data["integrations"][0].update(platform_versions="^0.5\n"),
        "invalid platform_versions",
    )
    # Dropping any external input must invalidate the recorded E2E digest.
    for name, paths in {
        "roxum-platform-spike": [
            "tests/platform-package/checks.sh",
            "tests/platform-package/negative/private-api/main.roc",
            "tests/platform-package/negative/private-api/PrivateApi.roc",
            "tests/platform-package/negative/purity/main.roc",
            "tests/platform-package/negative/purity/PurityViolation.roc",
        ],
        "roxum-postgres": ["integrations/roxum-postgres/example/config/base.toml"],
        "roxum-sse": ["integrations/roxum-sse/example/checks.sh"],
        "roxum-http-client": ["tests/http-client/config/base.toml", "tests/http-client/variant.sh"],
        "roxum-cors": ["tests/files/http2_files.py"],
        "roxum-grpc": [
            "LICENSE",
            ".roc-revision",
            "libraries/roc-protobuf/DISTRIBUTION.md",
            "libraries/roc-protobuf/compatibility.json",
            "tools/protobuf_distribution.py",
            "tools/release-integrations.py",
            "tools/integration_manifest.py",
            "tools/protoc-gen-roc/protoc-gen-roc",
            "libraries/roc-protobuf/package/main.roc",
            "libraries/roc-protobuf/package/ProtobufScalar.roc",
            "libraries/roc-protobuf/package/ProtobufWire.roc",
        ],
    }.items():
        for path in paths:
            manifest = copy.deepcopy(BASE)
            entry = next(item for item in manifest["integrations"] if item["name"] == name)
            entry["compatibility_files"] = [file for file in entry["compatibility_files"] if file != path]
            expect_invalid(
                f"{name} without {path}", manifest,
                f"compatibility lock is stale: {name}", refresh=False,
            )
    expect_failure(
        "application platform mismatch",
        lambda data: data["integrations"][0].update(
            applications=["tests/platform-package/identity/mismatched-root.roc"]
        ),
        "application platform mismatch",
    )
    for limit in (-1, 0, True, 65536.5, "65536", None):
        expect_failure(
            f"invalid expanded size limit {limit!r}",
            lambda data: data["integrations"][0].update(max_unpacked_bytes=limit),
            "max_unpacked_bytes must be a positive integer",
            refresh=True,
        )
    fixture = "tests/platform-package/integration/main.roc"
    package = (ROOT / fixture).parent
    size = sum(path.stat().st_size for path in package.glob("*.roc"))
    index = next(i for i, entry in enumerate(BASE["integrations"]) if entry["package_root"] == fixture)
    expect_failure(
        "expanded size one byte over the limit",
        lambda data: data["integrations"][index].update(max_unpacked_bytes=size - 1),
        "exceeds unpacked size limit",
    )
    for limit in (size, size + 1):
        manifest = copy.deepcopy(BASE)
        manifest["integrations"][index]["max_unpacked_bytes"] = limit
        result = run_manifest(manifest)
        if result.returncode:
            raise RuntimeError(f"expanded size {size} with limit {limit}: {result.stderr}")
    print("M9P-3 manifest failure matrix: PASS")


if __name__ == "__main__":
    main()
