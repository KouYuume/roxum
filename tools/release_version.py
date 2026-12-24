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
from typing import NamedTuple, Optional

from integration_manifest import PRERELEASE_SUFFIX, VERSION_CORE

ROOT = Path(__file__).resolve().parent.parent
CHANGELOG = ROOT / "CHANGELOG.md"
MANIFEST = ROOT / "integrations/compatibility.json"

UNRELEASED = "Unreleased"
RELEASE = re.compile(rf"^{VERSION_CORE}$")
PRERELEASE = re.compile(rf"^{VERSION_CORE}{PRERELEASE_SUFFIX}$")
KINDS = ("Breaking changes", "Added", "Fixed")
LIST_MARKER = re.compile(r"^ {0,3}(?:[-+*]|[0-9]{1,9}[.)])(?: {1,4}(?! )| |$)")
THEMATIC_BREAK = re.compile(r" {0,3}(?:(?:- *){3,}|(?:\* *){3,}|(?:_ *){3,})")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
QUOTE = re.compile(r"^ {0,3}> ?")
ANGLE_DESTINATION = r"<(?:\\.|[^<>\r\n\\])*>"
LINK_TITLE = r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\((?:\\.|[^()\\])*\))"""
LINK_SUFFIX = rf"(?:\s+{LINK_TITLE})?\s*"
LABEL = r"\[((?:\\.|[^\[\]\\]){1,999})\]"
REFERENCE = re.compile(rf" {{0,3}}{LABEL}:\s*(.+)")
INVISIBLE = r"(?:\s|<br\s*/?>|<!--(?:(?!-->).)*-->)"
EMPTY_INLINE = re.compile(rf"{INVISIBLE}|\[{INVISIBLE}*\](?:\(\s*|{LABEL})", re.IGNORECASE | re.DOTALL)
ANGLE = re.compile(ANGLE_DESTINATION)
LINK_END = re.compile(rf"{LINK_SUFFIX}\)")
DEFINITION_END = re.compile(LINK_SUFFIX)
COMMENT = re.compile(r"^ {0,3}<!--")


class Invalid(Exception):
    pass


def destination_end(content, pos):
    """Only a bare destination needs balanced parentheses."""
    if content.startswith("<", pos):
        angle = ANGLE.match(content, pos)
        return angle.end() if angle else None
    depth = 0
    while pos < len(content):
        char = content[pos]
        if char.isspace() or (char == ")" and not depth):
            break
        if char == "\\" and pos + 1 < len(content) and not content[pos + 1].isspace():
            pos += 1
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        pos += 1
    return None if depth else pos


def label_key(label):
    return " ".join(label.split()).casefold()


def definition(content):
    match = REFERENCE.fullmatch(content)
    if not match:
        return None
    end = destination_end(match[2], 0)
    if end and DEFINITION_END.fullmatch(match[2], end):
        return label_key(match[1]) or None
    return None


def skip_empty_inline(content, references=()):
    """Skip formatting before text or comments, keeping incomplete links visible."""
    pos = 0
    while token := EMPTY_INLINE.match(content, pos):
        if token[1] is not None:
            if label_key(token[1]) not in references:
                break
            pos = token.end()
        elif token[0].startswith("["):
            dest = destination_end(content, token.end())
            end = LINK_END.match(content, dest) if dest is not None else None
            if not end:
                break
            pos = end.end()
        else:
            pos = token.end()
    return content[pos:]


class ChangelogLine(NamedTuple):
    original: str
    structural: str
    item: Optional[str] = None
    new_block: bool = False
    reference: Optional[str] = None
    literal: bool = False


def changelog_lines(lines):
    fence = ""
    comment = False
    # Each list item requires relative indentation, each quote a fresh > marker.
    containers = []
    paragraph = False
    for line in lines:
        new_block = False
        content = line.expandtabs(4)
        for index, indent in enumerate(containers):
            if indent is None:
                quote = QUOTE.match(content)
                if quote:
                    content = content[quote.end():]
                    continue
            elif not content.strip() or content.startswith(" " * indent):
                content = content[indent:]
                continue
            # A paragraph may continue without repeated quote or indentation markers.
            if (paragraph and content.strip() and not content.lstrip().startswith("#")
                    and not any(pattern.match(content) for pattern in (LIST_MARKER, QUOTE, FENCE, COMMENT))
                    and not THEMATIC_BREAK.fullmatch(content)):
                break
            # An open block cannot extend beyond its enclosing list item or quote.
            new_block = True
            del containers[index:]
            fence = ""
            comment = False
            break
        starts_item = False
        structural = line
        if not fence and not comment:
            while not THEMATIC_BREAK.fullmatch(content):
                if quote := QUOTE.match(content):
                    new_block = True
                    containers.append(None)
                    content = content[quote.end():]
                    continue
                item = LIST_MARKER.match(content)
                if not item:
                    break
                if not starts_item and containers and containers[0] is None:
                    structural = content
                starts_item = True
                # An empty marker has one implied space of list padding.
                width = item.end()
                if not content[item.end():].strip():
                    width = len(item[0].rstrip(" ")) + 1
                containers.append(width)
                content = content[item.end():]
        if new_block or starts_item or not content.strip():
            paragraph = False
        marker = FENCE.match(content)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip(" \t"):
                fence = ""
            literal = bool(fence and content.strip() and any(indent is not None for indent in containers))
            yield ChangelogLine(line, "", literal=literal)
            continue
        in_item = any(indent is not None for indent in containers)
        if in_item and not paragraph and not comment and content.startswith("    ") and content.strip():
            yield ChangelogLine(line, line, content, literal=True)
            continue
        reference = None if comment or paragraph else definition(content)
        if comment or COMMENT.match(content):
            paragraph = False
            # A closing line can contain more comments and then visible item text.
            if not comment:
                content = content.partition("<!--")[2]
            while True:
                _, end, content = content.partition("-->")
                comment = not end
                content = content.lstrip()
                if not content.startswith("<!--"):
                    break
                content = content[4:]
            if not starts_item:
                structural = ""
        elif marker and (marker[1][0] == "~" or "`" not in marker[2]):
            paragraph = False
            fence = marker[1]
            content = ""
        elif THEMATIC_BREAK.fullmatch(content):
            paragraph = False
            yield ChangelogLine(line, "")
            continue
        item_text = content if in_item and content.strip() else None
        # Definitions cannot interrupt ordinary paragraphs, including outside a list.
        paragraph = bool(content.strip() and not reference and not fence and not comment
                         and not content.startswith(("    ", "#", ">")))
        yield ChangelogLine(line, structural, item_text, new_block or starts_item, reference)


def sections(text):
    """The `## ` sections of the changelog, in order, as (title, body) pairs."""
    lines = text.splitlines()
    if not lines or lines[0] != "# Changelog":
        raise Invalid("CHANGELOG.md must start with `# Changelog`")
    found = []
    has_kind = False
    for parsed in changelog_lines(lines[1:]):
        line, visible = parsed.original, parsed.structural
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
    # Resolve forward references after collecting definitions in the release notes.
    references = set()
    paragraphs = []
    current = []
    for parsed in changelog_lines(body.splitlines()):
        if parsed.literal:
            return True
        if parsed.item is None or parsed.new_block:
            current = []
        if not current and parsed.reference:
            references.add(parsed.reference)
        elif parsed.item:
            if not current:
                paragraphs.append(current)
            current.append(parsed.item)
    return any(skip_empty_inline("\n".join(lines), references) for lines in paragraphs)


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
