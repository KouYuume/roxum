#!/usr/bin/env python3
"""The version a release publishes, and its notes in CHANGELOG.md.

    python3 tools/release_version.py           print the version a release of
                                               this commit publishes; fail when
                                               the commit is not ready for one
    python3 tools/release_version.py --check   check CHANGELOG.md, and that it
                                               has a section for the current
                                               version

The core version in integrations/compatibility.json is the release's version
and tag (v<version>). CHANGELOG.md has a `## Unreleased` section for changes
not yet released and a `## <version>` section for each release, newest first.
A section's entries go under `### Breaking changes`, `### Added`, or
`### Fixed` (docs/design/versioning.md).
"""
import json
import re
import sys
from pathlib import Path

from integration_manifest import VERSION_CORE

ROOT = Path(__file__).resolve().parent.parent
CHANGELOG = ROOT / "CHANGELOG.md"
MANIFEST = ROOT / "integrations/compatibility.json"

UNRELEASED = "Unreleased"
RELEASE = re.compile(rf"^{VERSION_CORE}$")
PRERELEASE = re.compile(rf"^{VERSION_CORE}-[0-9A-Za-z.-]+$")
KINDS = ("Breaking changes", "Added", "Fixed")
LIST_MARKER = re.compile(r"^ {0,3}(?:[-+*]|[0-9]{1,9}[.)])(?: {1,4}(?! )| |$)")
THEMATIC_BREAK = re.compile(r" {0,3}(?:(?:- *){3,}|(?:\* *){3,}|(?:_ *){3,})")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
COMMENT = re.compile(r"^ {0,3}<!--")


class Invalid(Exception):
    pass


def changelog_lines(lines):
    """Yield the original line for release notes and the text to check for entries and headings."""
    fence = ""
    comment = False
    item_indents = [0]
    for line in lines:
        content = line.expandtabs(4)
        if content.strip():
            leading = len(content) - len(content.lstrip(" "))
            while leading < item_indents[-1]:
                item_indents.pop()
                fence = ""
                comment = False
        content = content[item_indents[-1]:]
        starts_item = False
        if not fence and not comment:
            while not THEMATIC_BREAK.fullmatch(content) and (item := LIST_MARKER.match(content)):
                starts_item = True
                # An empty marker has one implied space of list padding.
                width = item.end()
                if not content[item.end():].strip():
                    width = len(item[0].rstrip(" ")) + 1
                item_indents.append(item_indents[-1] + width)
                content = content[item.end():]
        marker = FENCE.match(content)
        if comment:
            comment = "-->" not in content
            yield line, ""
        elif fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip(" \t"):
                fence = ""
            yield line, ""
        elif COMMENT.match(content):
            # Keep an item's marker so an indented continuation can supply its text.
            prefix, _, rest = line.partition("<!--")
            _, end, suffix = rest.partition("-->")
            while suffix.lstrip().startswith("<!--"):
                _, end, suffix = suffix.lstrip()[4:].partition("-->")
            comment = not end
            yield line, prefix + suffix if starts_item else ""
        elif marker and (marker[1][0] == "~" or "`" not in marker[2]):
            fence = marker[1]
            yield line, line
        else:
            yield line, line if starts_item or not THEMATIC_BREAK.fullmatch(content) else ""


def sections(text):
    """The `## ` sections of the changelog, in order, as (title, body) pairs."""
    lines = text.splitlines()
    if not lines or lines[0] != "# Changelog":
        raise Invalid("CHANGELOG.md must start with `# Changelog`")
    found = []
    has_kind = False
    for line, visible in changelog_lines(lines[1:]):
        if visible.startswith("## "):
            found.append((line[3:].strip(), []))
            has_kind = False
            continue
        if visible.startswith("### "):
            if not found:
                raise Invalid(f"`{line}` comes before any `## ` section")
            if line[4:].strip() not in KINDS:
                raise Invalid(f"`{line}` in {found[-1][0]}: use one of " + ", ".join(f"`### {kind}`" for kind in KINDS))
            has_kind = True
        elif visible.startswith("#"):
            raise Invalid(f"unexpected heading `{line}`")
        elif not has_kind and LIST_MARKER.match(visible.expandtabs(4)):
            if not found:
                raise Invalid(f"`{line}` comes before any `## ` section")
            raise Invalid(f"entry in `## {found[-1][0]}` must follow a change category heading")
        if found:
            found[-1][1].append(line)
    titles = [title for title, _ in found]
    for title in titles:
        if title != UNRELEASED and not RELEASE.fullmatch(title):
            raise Invalid(f"`## {title}`: a section is `## {UNRELEASED}` or `## MAJOR.MINOR.PATCH`")
    if len(set(titles)) != len(titles):
        raise Invalid("a section appears twice")
    if not titles or titles[0] != UNRELEASED:
        raise Invalid(f"`## {UNRELEASED}` must be the first section")
    versions = [tuple(int(part) for part in title.split(".")) for title in titles[1:]]
    if versions != sorted(versions, reverse=True):
        raise Invalid("release sections must be newest first")
    return [(title, "\n".join(body).lstrip("\n").rstrip()) for title, body in found]


def has_entries(body):
    continuation_indent = None
    for _, line in changelog_lines(body.splitlines()):
        if not line.strip():
            continue
        if continuation_indent is not None:
            if line.expandtabs(4).startswith(" " * continuation_indent):
                return True
            continuation_indent = None
        line = line.expandtabs(4)
        marker = LIST_MARKER.match(line)
        if marker:
            if line[marker.end():].strip():
                return True
            continuation_indent = len(marker[0].rstrip(" ")) + 1
    return False


def notes(version, text=None):
    """The changelog section for a version: its own section for a release,
    `## Unreleased` for a pre-release."""
    text = CHANGELOG.read_text() if text is None else text
    title = UNRELEASED if PRERELEASE.fullmatch(version) else version
    for found, body in sections(text):
        if found == title:
            return body
    raise Invalid(f"CHANGELOG.md has no `## {title}` section for version {version}")


def release_version(manifest, text):
    """The version to publish, after checking that everything says the same."""
    version = manifest["core"]["version"]
    if not RELEASE.fullmatch(version):
        raise Invalid(f"the core version {version} is not a release version (MAJOR.MINOR.PATCH)")
    found = sections(text)
    if len(found) < 2 or found[1][0] != version:
        raise Invalid(f"the newest release section in CHANGELOG.md must be `## {version}`")
    if not has_entries(found[1][1]):
        raise Invalid(f"`## {version}` in CHANGELOG.md has no entries")
    if has_entries(found[0][1]):
        raise Invalid(f"`## {UNRELEASED}` still has entries; move them into `## {version}`")
    for integration in manifest["integrations"]:
        if not integration["package_root"].startswith("integrations/"):
            continue
        if not RELEASE.fullmatch(integration["version"]):
            raise Invalid(f"{integration['name']} {integration['version']} is not a release version")
    return version


def main():
    manifest = json.loads(MANIFEST.read_text())
    text = CHANGELOG.read_text()
    try:
        if sys.argv[1:] == ["--check"]:
            notes(manifest["core"]["version"], text)
            print(f"CHANGELOG.md has a section for {manifest['core']['version']}")
        elif sys.argv[1:] == []:
            print(release_version(manifest, text))
        else:
            sys.exit(__doc__)
    except Invalid as error:
        print(f"release version: {error}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
