#!/usr/bin/env python3
"""A compatibility digest records that an integration was checked, so nothing
may be listed that the release gate does not run: every package under
integrations/ is in the manifest, and every application of the manifest is built
and run by a test in tools/check.py. Its directly invoked verification
scripts must also contribute to the compatibility digest."""
import importlib.util
import json
import pathlib
import sys

from integration_manifest import package_files

ROOT = pathlib.Path(__file__).resolve().parents[1]


def load_runner():
    spec = importlib.util.spec_from_file_location("check", ROOT / "tools" / "check.py")
    check = importlib.util.module_from_spec(spec)
    sys.modules["check"] = check
    spec.loader.exec_module(check)
    return check


def application_problems(integrations, runner):
    scripts_by_app = {}
    for test in runner.TESTS:
        scripts = set()
        for command in [*test.checks, test.verify]:
            # ROC_BIN can itself be a local wrapper script.
            if command[:2] == [runner.ROC, "test"]:
                continue
            for arg in command:
                path = pathlib.Path(arg)
                if path.suffix in (".py", ".sh") and not path.is_absolute():
                    scripts.add(path)
        for application in test.apps.values():
            scripts_by_app.setdefault(application, set()).update(scripts)

    for integration in integrations:
        required = set()
        for application in integration["applications"]:
            if application not in scripts_by_app:
                yield f"{integration['name']}: no test in tools/check.py runs {application}"
            else:
                required.update(scripts_by_app[application])
        covered = {path.resolve() for path in package_files(ROOT / integration["package_root"])}
        covered.update((ROOT / name).resolve() for name in integration["compatibility_files"])
        for script in sorted(required):
            if (ROOT / script).resolve() not in covered:
                yield f"{integration['name']}: missing verification script in compatibility_files: {script}"


def main():
    manifest = json.loads((ROOT / "integrations" / "compatibility.json").read_text())
    problems = []

    listed = {integration["package_root"] for integration in manifest["integrations"]}
    for package in sorted((ROOT / "integrations").glob("*/package/main.roc")):
        name = package.relative_to(ROOT).as_posix()
        if name not in listed:
            problems.append(f"{name} is not in the manifest")

    problems.extend(application_problems(manifest["integrations"], load_runner()))

    if problems:
        for problem in problems:
            print(problem, file=sys.stderr)
        raise SystemExit(1)
    print(f"{len(manifest['integrations'])} integrations are listed, and a test runs each application")


if __name__ == "__main__":
    main()
