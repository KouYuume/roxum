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
import html
import json
import re
import sys
from pathlib import Path
from typing import NamedTuple

from integration_manifest import PRERELEASE_SUFFIX, VERSION_CORE

ROOT = Path(__file__).resolve().parent.parent
CHANGELOG = ROOT / "CHANGELOG.md"
MANIFEST = ROOT / "integrations/compatibility.json"

UNRELEASED = "Unreleased"
RELEASE = re.compile(rf"^{VERSION_CORE}$")
PRERELEASE = re.compile(rf"^{VERSION_CORE}{PRERELEASE_SUFFIX}$")
KINDS = ("Breaking changes", "Added", "Fixed")
LIST_MARKER = re.compile(r"^ {0,3}(?:[-+*]|[0-9]{1,9}[.)])(?: {1,4}(?! )| |$)")
SETEXT = re.compile(r" {0,3}(?:=+|-+) *")
THEMATIC_BREAK = re.compile(r" {0,3}(?:(?:- *){3,}|(?:\* *){3,}|(?:_ *){3,})")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
HEADING = re.compile(r"^ {0,3}#{1,6}(?: |$)")
# HTML blocks that interrupt paragraphs and multi-line reference titles.
# https://spec.commonmark.org/0.31.2/#html-blocks
BLOCK_NAMES = (
    r"(?:address|article|aside|base(?:font)?|blockquote|body|caption|center|col(?:group)?|"
    r"dd|details|dialog|dir|div|dl|dt|fieldset|figcaption|figure|footer|form|frame(?:set)?|h[1-6]|head(?:er)?|"
    r"hr|html|iframe|legend|li|link|main|menu(?:item)?|nav|noframes|ol|optgroup|option|p|param|search|section|"
    r"summary|table|tbody|td|tfoot|th|thead|title|tr|track|ul)"
)
BLOCK_TAG = rf"/?{BLOCK_NAMES}(?: |/?>|$)"
RAW_TAG = r"(?:pre|script|style|textarea)"
RAW_START = re.compile(rf" {{0,3}}<({RAW_TAG})(?:[ \n]|>|$)", re.IGNORECASE)
HTML_BLOCK = re.compile(
    rf"^ {{0,3}}<(?:[!?]|{BLOCK_TAG}|{RAW_TAG}(?: |>|$))",
    re.IGNORECASE,
)
QUOTE = re.compile(r"^ {0,3}> ?")
ANGLE_DESTINATION = r"<(?:\\.|[^<>\r\n\\])*>"
LINK_TITLE = r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\((?:\\.|[^()\\])*\))"""
LINK_SUFFIX = rf"(?:\s+{LINK_TITLE})?\s*"
LABEL_CHAR = r"(?:\\.|[^\[\]\\])"
LABEL = rf"\[({LABEL_CHAR}{{1,999}})\]"
OPEN_LABEL = re.compile(rf" {{0,3}}\[{LABEL_CHAR}{{0,998}}")
REFERENCE = re.compile(rf" {{0,3}}{LABEL}:[ \t]*")
ENTITY = re.compile(r"&(?:#[0-9]{1,7}|#[xX][0-9a-fA-F]{1,6}|[A-Za-z][A-Za-z0-9]+);")
# Only skip complete tags. A quoted attribute may contain a literal '>'.
ATTRIBUTE_VALUE = r"""(?:"[^"]*"|'[^']*'|[^\s"'=<>\x60]+)"""
ATTRIBUTE = rf"\s+[A-Za-z_:][A-Za-z0-9_.:-]*(?:\s*=\s*{ATTRIBUTE_VALUE})?"
PAIRED_TAG = (
    rf"(?:{BLOCK_NAMES}|pre|textarea|span|em|strong|a|b|i|u|s|del|ins|mark|small|sub|sup|code|kbd|samp|var|abbr|cite|q|time|dfn|"
    r"bdi|bdo|ruby|rt|rp|rb|rtc|label|data|font|big|strike|tt|acronym|nobr)"
)
EMPTY_TAG = rf"(?:</{PAIRED_TAG}\s*>|<(?:{PAIRED_TAG}|br|wbr)(?:{ATTRIBUTE})*\s*/?>)"
# Unicode 16.0 Default_Ignorable_Code_Point plus whitespace.
# https://www.unicode.org/Public/16.0.0/ucd/DerivedCoreProperties.txt
# Keep these characters in the source so they cannot join separate pieces of markup.
BLANK_CHAR = (
    r"[\s\u00ad\u034f\u061c\u115f-\u1160\u17b4-\u17b5\u180b-\u180f"
    r"\u200b-\u200f\u202a-\u202e\u2060-\u206f\u3164\ufe00-\ufe0f\ufeff\uffa0"
    r"\ufff0-\ufff8\U0001bca0-\U0001bca3\U0001d173-\U0001d17a\U000e0000-\U000e0fff]"
)
BLANK_TEXT = re.compile(rf"{BLANK_CHAR}*")
# Match entire backtick runs. Character references inside code are literal text.
BLANK_CODE = rf"(?P<ticks>`+)(?!`){BLANK_CHAR}+(?P=ticks)(?!`)"
# A backslash makes a hard break only before a newline within the same paragraph.
INVISIBLE = rf"(?:{EMPTY_TAG}|{BLANK_CODE}|{BLANK_CHAR}|\\\n|<!--(?:(?!-->).)*-->)"
EMPHASIS = re.compile(r"\*+|_+")
# These block wrappers end at a blank line. Markdown inside is literal text.
HTML_WRAPPER = re.compile(rf"^ {{0,3}}<{BLOCK_TAG}", re.IGNORECASE)
STANDALONE_TAG = re.compile(rf" {{0,3}}{EMPTY_TAG} *", re.IGNORECASE)
# Script and style contents are hidden. Textarea contents are literal text
# except for character references, so nested markup there is visible.
RAW_ELEMENT = re.compile(
    rf"<(script|style|textarea)(?:{ATTRIBUTE})*\s*>(.*?)(?:</\1\s*>|\Z)",
    re.IGNORECASE | re.DOTALL,
)
EMPTY_HTML = re.compile(rf"(?:{EMPTY_TAG}|{BLANK_CHAR}|<!--(?:(?!-->).)*-->)", re.IGNORECASE | re.DOTALL)
EMPTY_INLINE = re.compile(INVISIBLE, re.IGNORECASE | re.DOTALL)
LINK_OPEN = re.compile(r"\]\(\s*")
REFERENCE_LINK = re.compile(rf"\]{LABEL}")
ANGLE = re.compile(ANGLE_DESTINATION)
LINK_END = re.compile(rf"{LINK_SUFFIX}\)")
TITLE_END = re.compile(rf"{LINK_TITLE}[ \t]*(?:\n|\Z)")
# A comment inside an otherwise empty HTML wrapper can span list markers.
BLOCK_COMMENT = re.compile(r" {0,3}<!--")
# Leave raw openings for the block scanner even when a comment follows.
RAW_COMMENT = re.compile(rf" {{0,3}}(?:(?!<{RAW_TAG}[\s>]){EMPTY_TAG}\s*)*<!--", re.IGNORECASE)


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


def reference_continuations(lines, index, containers):
    """Stop at the next block, retaining only text inside the enclosing list or quote."""
    for i in range(index + 1, len(lines)):
        line = lines[i].expandtabs(4)
        for indent in containers:
            if indent is None:
                if quote := QUOTE.match(line):
                    line = line[quote.end():]
            elif line.startswith(" " * indent):
                line = line[indent:]
        if (not line.strip() or THEMATIC_BREAK.fullmatch(line)
                or any(pattern.match(line) for pattern in (HEADING, LIST_MARKER, QUOTE, FENCE, HTML_BLOCK))):
            break
        yield line


def definition(lines, index, content, containers):
    """Resolve a definition before deciding if the next line continues a list."""
    continuation = reference_continuations(lines, index, containers)
    while OPEN_LABEL.fullmatch(content):
        line = next(continuation, None)
        if line is None:
            return None
        content += "\n" + line
        index += 1
    match = REFERENCE.match(content)
    if not match or not (key := label_key(match[1])):
        return None
    destination = content[match.end():]
    if not destination:
        destination = next(continuation, "").lstrip()
        index += 1
    end = destination_end(destination, 0)
    if not end:
        return None
    tail = destination[end:]
    # A malformed title on a separate line leaves the destination valid.
    # On the same line it invalidates the entire definition.
    fallback = None
    if not tail.strip():
        fallback = key, index
        tail = next(continuation, "")
        index += 1
    elif not tail[0].isspace():
        return None
    title = tail.lstrip()
    if not title.startswith(('"', "'", "(")):
        return fallback
    parts = [title]
    if not TITLE_END.fullmatch(title):
        parts.extend(continuation)
    suffix = TITLE_END.match("\n".join(parts))
    if not suffix:
        return fallback
    return key, index + suffix[0].rstrip("\n").count("\n")


def consume_emphasis(content, marker, markers):
    """One delimiter run may close a span and open the adjacent span."""
    char = marker[0][0]
    width = len(marker[0])
    opens = marker.end() < len(content) and not content[marker.end()].isspace()
    closes = marker.start() > 0 and not content[marker.start() - 1].isspace()
    while closes and width and markers and markers[-1][0] == char:
        _, remaining, original, dual = markers[-1]
        # The rule of three uses the original run lengths, even for partial matches.
        if (dual or opens) and (original + len(marker[0])) % 3 == 0 and original % 3:
            break
        markers.pop()
        if remaining > width:
            markers.append((char, remaining - width, original, dual))
        width = max(0, width - remaining)
    if width:
        if not opens:
            return False
        markers.append((char, width, len(marker[0]), closes))
    return True


def empty_inline_end(content, pos, references, *, in_label=False, raw_html=False):
    """Return the end of empty content, or None for visible text or incomplete markup."""
    invisible = EMPTY_HTML if raw_html else EMPTY_INLINE
    markers = []
    while pos < len(content):
        if element := RAW_ELEMENT.match(content, pos):
            if element[1].lower() == "textarea":
                text = ENTITY.sub(lambda match: html.unescape(match[0]), element[2])
                if not BLANK_TEXT.fullmatch(text):
                    return None
            pos = element.end()
        elif token := invisible.match(content, pos):
            pos = token.end()
        elif entity := ENTITY.match(content, pos):
            # Character references are text and cannot introduce fresh markup.
            if not BLANK_TEXT.fullmatch(html.unescape(entity[0])):
                return None
            pos = entity.end()
        elif raw_html:
            return None
        elif marker := EMPHASIS.match(content, pos):
            if not consume_emphasis(content, marker, markers):
                return None
            pos = marker.end()
        elif in_label and content[pos] == "]":
            return None if markers else pos
        elif content[pos] == "[" and not in_label:
            # Emphasis must balance within the label. Links cannot nest.
            end = empty_inline_end(content, pos + 1, references, in_label=True)
            if end is None:
                return None
            if link := LINK_OPEN.match(content, end):
                dest = destination_end(content, link.end())
                suffix = LINK_END.match(content, dest) if dest is not None else None
                if not suffix:
                    return None
                pos = suffix.end()
            elif link := REFERENCE_LINK.match(content, end):
                if label_key(link[1]) not in references:
                    return None
                pos = link.end()
            else:
                # Collapsed and shortcut references reuse the link text as label.
                if label_key(content[pos + 1:end]) not in references:
                    return None
                pos = end + 1
                if content.startswith("[]", pos):
                    pos += 2
        else:
            return None
    return None if in_label or markers else pos


class ChangelogLine(NamedTuple):
    original: str
    structural: str
    item: str = ""
    new_block: bool = False
    reference: str = ""
    literal: bool = False
    heading: bool = False
    raw_html: bool = False


TAG_START = re.compile(r"<!--|</?([a-z][a-z0-9:-]*)(?=[\s/>]|$)", re.IGNORECASE)
TAG_END = re.compile(r"""(?:[^<>"']|"[^"]*"|'[^']*')*(>|(?=<))""")


def starts_raw_element(content):
    # A wrapper or line break can precede a multiline raw element in a list.
    pos = 0
    while not RAW_START.match(content, pos):
        prefix = EMPTY_HTML.match(content, pos) or ENTITY.match(content, pos)
        if not prefix:
            return False
        if content[pos] == "&" and not BLANK_TEXT.fullmatch(html.unescape(prefix[0])):
            return False
        pos = prefix.end()
    return True


def scan_html(content, blocks):
    """Update open blocks and return any unfinished tag for the next line."""
    pos = 0
    while pos < len(content):
        tag = blocks[-1] if blocks else ""
        if tag == "!--":
            end = content.find("-->", pos)
            if end < 0:
                break
            blocks.pop()
            pos = end + 3
            continue
        # Unlike script, style and textarea, pre can contain markup and comments.
        if tag and tag != "pre":
            closing = re.search(rf"</{tag}\s*(>|\Z)", content[pos:], re.IGNORECASE)
            if not closing:
                break
            if not closing[1]:
                return f"</{tag} "
            pos += closing.end()
            blocks.pop()
            continue
        opening = TAG_START.search(content, pos)
        if not opening:
            break
        if opening[0] == "<!--":
            blocks.append("!--")
            pos = opening.end()
            continue
        # Consume the entire tag, including quoted attributes containing '<' or '>'.
        end = TAG_END.match(content, opening.end())
        if not end:
            return content[opening.start():] + "\n"
        if not end[1]:
            # A new unquoted '<' ends a fragment in a preformatted example.
            pos = end.end()
            continue
        name = opening[1].lower()
        if opening[0].startswith("</"):
            if tag == name:
                blocks.pop()
        elif re.fullmatch(RAW_TAG, name):
            blocks.append(name)
        pos = end.end()
    return ""


def changelog_lines(lines):
    fence = ""
    blocks = []
    inline_raw = False
    pending_tag = ""
    comment = False
    # Each list item requires relative indentation, each quote a fresh > marker.
    containers = []
    raw_html = False
    raw_comment = False
    paragraph = False
    reference_end = -1
    for index_in_file, line in enumerate(lines):
        if index_in_file <= reference_end:
            yield ChangelogLine(line, "")
            continue
        new_block = False
        lazy_continuation = False
        content = line.expandtabs(4)
        for index, indent in enumerate(containers):
            if indent is None:
                quote = QUOTE.match(content)
                if quote:
                    content = content[quote.end():]
                    continue
            elif not content.strip(" ") or content.startswith(" " * indent):
                content = content[indent:]
                continue
            # A paragraph may continue without repeated quote or indentation markers.
            if ((paragraph or inline_raw) and content.strip(" ")
                    and not any(pattern.match(content) for pattern in (HEADING, LIST_MARKER, QUOTE, FENCE, HTML_BLOCK))
                    and not THEMATIC_BREAK.fullmatch(content)):
                lazy_continuation = True
                break
            # An open block cannot extend beyond its enclosing list item or quote.
            new_block = True
            del containers[index:]
            fence = ""
            blocks.clear()
            inline_raw = False
            pending_tag = ""
            comment = False
            break
        # Tabs have been expanded. Unicode whitespace does not end an HTML block.
        if new_block or (raw_html and not content.strip(" ")):
            raw_html = False
            if not blocks and not RAW_START.match(pending_tag):
                pending_tag = ""
        # An underline closes the preceding paragraph without adding visible text.
        if paragraph and not new_block and not lazy_continuation and SETEXT.fullmatch(content):
            paragraph = False
            yield ChangelogLine(line, "")
            continue
        starts_item = False
        structural = line
        if not blocks and not pending_tag and not fence and not comment and not raw_html:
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
                if not content[item.end():].strip(" "):
                    width = len(item[0].rstrip(" ")) + 1
                containers.append(width)
                content = content[item.end():]
        if new_block or starts_item or not content.strip(" "):
            paragraph = False
        marker = FENCE.match(content)
        in_item = any(indent is not None for indent in containers)
        # Raw text blocks extend across blank lines through their closing tag.
        if blocks or (not fence and not comment and not raw_html and (pending_tag or RAW_START.match(content))):
            paragraph = False
            pending_tag = scan_html(pending_tag + content, blocks)
            # Only an unfinished raw opening can extend a standalone block.
            if pending_tag and not blocks and not raw_html and not RAW_START.match(pending_tag):
                pending_tag = ""
            # An empty item ends a paragraph in has_entries. Keep blank lines
            # inside this block so comments and elements remain contiguous.
            item_text = (content or " ") if in_item else ""
            yield ChangelogLine(line, structural if starts_item else "", item_text,
                                new_block or starts_item, raw_html=not inline_raw)
            if not blocks and not pending_tag:
                paragraph = inline_raw
                inline_raw = False
            continue
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip(" \t"):
                fence = ""
            literal = bool(fence and in_item and not BLANK_TEXT.fullmatch(content))
            yield ChangelogLine(line, "", literal=literal)
            continue
        if (in_item and not paragraph and not comment and not raw_html and content.startswith("    ")
                and not BLANK_TEXT.fullmatch(content)):
            yield ChangelogLine(line, line, content, literal=True)
            continue
        if raw_html:
            structural = ""
        elif ((not comment or raw_comment)
              and (HTML_WRAPPER.match(content) or (not paragraph and STANDALONE_TAG.fullmatch(content)))):
            raw_html = True
            paragraph = False
            new_block = True
        elif not comment and not paragraph:
            if result := definition(lines, index_in_file, content, containers):
                key, reference_end = result
                yield ChangelogLine(line, structural, reference=key)
                continue
        # Inside a paragraph the inline parser keeps the tags before a comment.
        comment_start = RAW_COMMENT if raw_html else BLOCK_COMMENT
        opening = None if comment else comment_start.match(content)
        if comment or opening:
            if opening:
                raw_comment = raw_html
            paragraph = False
            # Skip complete tags, including comment delimiters inside quoted attributes.
            while True:
                if opening:
                    content = content[opening.end():]
                _, end, content = content.partition("-->")
                comment = not end
                content = content.lstrip()
                opening = comment_start.match(content)
                if not opening:
                    break
            if not starts_item:
                structural = ""
            # A block comment consumes its entire closing line as raw HTML.
            # The next line resumes Markdown unless a wrapper is still open.
            if not raw_html:
                # Empty tags may precede a raw element on the same line.
                unfinished = scan_html(content, blocks)
                if blocks or RAW_START.match(unfinished):
                    pending_tag = unfinished
                yield ChangelogLine(line, structural, content if in_item else "", True, raw_html=True)
                continue
        elif not raw_html and marker and (marker[1][0] == "~" or "`" not in marker[2]):
            paragraph = False
            fence = marker[1]
            content = ""
        elif not raw_html and THEMATIC_BREAK.fullmatch(content):
            paragraph = False
            yield ChangelogLine(line, "")
            continue
        # A comment can outlast the raw block that opened it.
        if raw_html:
            pending_tag = scan_html(pending_tag + content, blocks)
            yield ChangelogLine(line, structural, content if in_item else "", new_block, raw_html=True)
            continue
        # A prefixed raw element can span lines without turning surrounding
        # Markdown into literal text. Block wrappers are handled above.
        if starts_raw_element(content):
            unfinished = scan_html(content, blocks)
            if blocks or RAW_START.match(unfinished):
                pending_tag = unfinished
                inline_raw = True
        # Definitions cannot interrupt ordinary paragraphs, including outside a list.
        paragraph = bool(content.strip(" ") and not inline_raw and not fence and not comment
                         and not HEADING.match(content) and (paragraph or not content.startswith(("    ", ">"))))
        if heading := HEADING.match(content):
            if not containers and HEADING.match(structural.expandtabs(4)):
                structural = structural.expandtabs(4).lstrip(" ")
            # A closing hash run requires a separator. Preserve C# and #123.
            content = re.sub(r"(?:^| )#+ *$", "", content[heading.end():])
        item_text = content if in_item and content.strip(" ") else ""
        yield ChangelogLine(line, structural, item_text, new_block or starts_item, heading=bool(heading))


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
            found.append((visible[3:].strip(), []))
            has_kind = False
            continue
        if visible.startswith("### "):
            if not found:
                raise Invalid(f"`{line}` comes before any `## ` section")
            if visible[4:].strip() not in KINDS:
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
        if parsed.reference:
            references.add(parsed.reference)
        # An ATX heading is a complete block, even without surrounding blank lines.
        if parsed.heading:
            current = []
            if parsed.item:
                paragraphs.append(([parsed.item], False))
            continue
        # Markdown after a comment's closing line starts a separate paragraph.
        if not parsed.item or parsed.new_block or (current and paragraphs[-1][1] != parsed.raw_html):
            current = []
        if parsed.item:
            if not current:
                paragraphs.append((current, parsed.raw_html))
            current.append(parsed.item)
    return any(empty_inline_end("\n".join(lines), 0, references, raw_html=raw_html) is None
               for lines, raw_html in paragraphs)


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
