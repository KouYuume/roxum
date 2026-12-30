"""The rules tools/release_version.py applies to CHANGELOG.md and the versions."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
import release_version  # noqa: E402
from release_version import Invalid  # noqa: E402


def manifest(core="0.2.0", integration="0.1.0", package_root="integrations/roxum-cors/package/main.roc"):
    return {
        "core": {"version": core},
        "integrations": [{"name": "roxum-cors", "version": integration, "package_root": package_root}],
    }


RELEASED = """# Changelog

## Unreleased

## 0.2.0

### Breaking changes

- A change.

## 0.1.0

### Added

- The first release.
"""


class Sections(unittest.TestCase):
    def test_top_level_html_cannot_start_a_release(self):
        for wrapper in ("div", "p", "section", "details", "table"):
            text = RELEASED.replace("## 0.2.0", f"<{wrapper}>\n## 0.2.0\n</{wrapper}>")
            with self.subTest(wrapper=wrapper), self.assertRaises(Invalid):
                release_version.release_version(manifest(), text)

    def test_wrapped_raw_elements_retain_their_text_rules(self):
        for tag in ("style", "script", "textarea"):
            for prefix, suffix in (("", ""), ("<span>", "</span>"), ("<br>", "")):
                for body in ("<!-- -->", "\n  sample"):
                    item = f"- {prefix}<{tag}>\n  {body}\n  </{tag}>{suffix}"
                    with self.subTest(item=item):
                        self.assertEqual(release_version.has_entries(item), tag == "textarea")

    def test_empty_preformatted_item_has_no_change_text(self):
        self.assertFalse(release_version.has_entries("- <pre>\n  </pre>"))
        self.assertTrue(release_version.has_entries("- <pre>\n  Changed\n  </pre>"))

    def test_raw_text_examples_are_not_release_structure(self):
        for tag in ("pre", "textarea", "script", "style"):
            block = f'<{tag}\n title="x">\n\n## Example\n</{tag}>'
            text = RELEASED.replace("## 0.2.0", block + "\n## 0.2.0")
            self.assertEqual(release_version.release_version(manifest(), text), "0.2.0")
            for marker in ("## 0.2.0", "- A change."):
                for gap in ("", "\n"):
                    block = f'<{tag.upper()} class="sample">\n{gap}{marker}\n</{tag}>'
                    with self.subTest(tag=tag, marker=marker, gap=gap), self.assertRaises(Invalid):
                        release_version.release_version(manifest(), RELEASED.replace(marker, block))
                    text = RELEASED.replace("## 0.2.0", block + "\n## 0.2.0")
                    self.assertEqual(release_version.release_version(manifest(), text), "0.2.0")

    def test_markup_after_raw_block_preserves_following_entries(self):
        text = RELEASED.replace("## 0.2.0", "<pre>\n<a\n</pre>\n\n## 0.2.0")
        self.assertEqual(release_version.release_version(manifest(), text), "0.2.0")
        for suffix in ('<img alt="x" src="x">', ' <br>', ' text'):
            text = RELEASED.replace("- A change.", f"<pre></pre>{suffix}\n\n- Fixed.")
            self.assertEqual([title for title, _ in release_version.sections(text)], ["Unreleased", "0.2.0", "0.1.0"])
            self.assertEqual(release_version.release_version(manifest(), text), "0.2.0")

    def test_comment_after_raw_opening_preserves_example_boundaries(self):
        for tag in ("pre", "textarea", "script", "style"):
            for gap in ("", "\n"):
                for example in ("- example", "## Example"):
                    block = f"<div>{gap}<{tag}><!-- x -->\n\n{example}\n</{tag}>\n</div>"
                    with self.subTest(block=block):
                        text = RELEASED.replace("- A change.", block)
                        with self.assertRaisesRegex(Invalid, "has no entries"):
                            release_version.release_version(manifest(), text)

    def test_indented_release_heading_separates_older_entries(self):
        for spaces in range(4):
            text = RELEASED.replace("- A change.", "").replace("## 0.1.0", " " * spaces + "## 0.1.0")
            with self.subTest(spaces=spaces), self.assertRaisesRegex(Invalid, "has no entries"):
                release_version.release_version(manifest(), text)

    def test_four_spaces_keep_a_heading_in_the_current_release_as_code(self):
        example = "    ## 0.1.0"
        text = RELEASED.replace("- A change.", "").replace("## 0.1.0", example)
        self.assertEqual([title for title, _ in release_version.sections(text)], ["Unreleased", "0.2.0"])
        self.assertIn(example, release_version.notes("0.2.0", text).splitlines())
        self.assertEqual(release_version.release_version(manifest(), text), "0.2.0")

    def test_accepts_unreleased_then_releases_newest_first(self):
        titles = [title for title, _ in release_version.sections(RELEASED)]
        self.assertEqual(titles, ["Unreleased", "0.2.0", "0.1.0"])

    def test_rejects_a_file_without_the_title(self):
        with self.assertRaisesRegex(Invalid, "must start with `# Changelog`"):
            release_version.sections("# Wrong title\n\n## Unreleased\n")

    def test_rejects_a_section_title_that_is_not_a_version(self):
        for title in ("v0.1.0", "0.1", "0.1.0-dev", "Next"):
            with self.subTest(title=title), self.assertRaises(Invalid):
                release_version.sections(f"# Changelog\n\n## Unreleased\n\n## {title}\n")

    def test_rejects_an_entry_kind_outside_the_three(self):
        with self.assertRaises(Invalid):
            release_version.sections("# Changelog\n\n## Unreleased\n\n## 0.1.0\n\n### Changed\n\n- x\n")

    def test_rejects_releases_out_of_order(self):
        with self.assertRaises(Invalid):
            release_version.sections("# Changelog\n\n## Unreleased\n\n## 0.1.0\n\n## 0.2.0\n")

    def test_entries_require_a_category_in_their_own_section(self):
        for section in ("Unreleased", "0.2.0", "0.1.0"):
            heading = f"## {section}\n"
            text = RELEASED.replace(heading, heading + "\n- Missing category.\n")
            with self.subTest(section=section):
                with self.assertRaises(Invalid) as error:
                    release_version.sections(text)
                self.assertIn(f"entry in `## {section}`", str(error.exception))

    def test_entries_before_unreleased_are_rejected(self):
        for entry in ("- Pending", "   * Pending", "1. Pending"):
            text = RELEASED.replace("## Unreleased", f"Introduction.\n\n{entry}\n\n## Unreleased")
            with self.subTest(entry=entry), self.assertRaisesRegex(Invalid, "before any"):
                release_version.sections(text)

    def test_compares_versions_as_numbers(self):
        titles = release_version.sections("# Changelog\n\n## Unreleased\n\n## 0.10.0\n\n## 0.9.0\n")
        self.assertEqual([title for title, _ in titles], ["Unreleased", "0.10.0", "0.9.0"])

    def test_rejects_unreleased_after_a_release(self):
        with self.assertRaises(Invalid):
            release_version.sections("# Changelog\n\n## 0.1.0\n\n## Unreleased\n")

    def test_rejects_a_changelog_without_sections(self):
        with self.assertRaisesRegex(Invalid, "Unreleased"):
            release_version.sections("# Changelog\n")

    def test_rejects_a_repeated_section(self):
        with self.assertRaises(Invalid):
            release_version.sections("# Changelog\n\n## Unreleased\n\n## 0.1.0\n\n## 0.1.0\n")


class Notes(unittest.TestCase):
    def test_a_release_uses_its_own_section(self):
        self.assertEqual(release_version.notes("0.1.0", RELEASED), "### Added\n\n- The first release.")

    def test_prerelease_identifiers(self):
        for suffix in ("rc.0", "rc.1", "rc.01x", "0-a", "-"):
            self.assertEqual(release_version.notes("0.3.0-" + suffix, RELEASED), "")
        for suffix in ("rc..2", "rc.01", ".rc", "rc.", "."):
            with self.subTest(suffix=suffix), self.assertRaises(Invalid):
                release_version.notes("0.3.0-" + suffix, RELEASED)

    def test_a_prerelease_uses_unreleased(self):
        text = "# Changelog\n\n## Unreleased\n\n### Fixed\n\n- A fix.\n"
        self.assertEqual(release_version.notes("0.3.0-dev", text), "### Fixed\n\n- A fix.")

    def test_a_missing_section_fails(self):
        with self.assertRaises(Invalid):
            release_version.notes("0.3.0", RELEASED)


class ReleaseVersion(unittest.TestCase):
    def test_release_numbers_are_canonical_ascii(self):
        for version in ("00.2.0", "0.02.0", "0.2.00", "０.２.０", "0.2.0\n"):
            with self.subTest(version=version), self.assertRaises(Invalid):
                release_version.release_version(manifest(core=version), RELEASED.replace("0.2.0", version))
            with self.subTest(integration=version), self.assertRaises(Invalid):
                release_version.release_version(manifest(integration=version), RELEASED)

    def test_rejects_a_changelog_without_unreleased(self):
        text = RELEASED.replace("## Unreleased\n", "")
        with self.assertRaisesRegex(Invalid, "Unreleased"):
            release_version.release_version(manifest(), text)
        with self.assertRaisesRegex(Invalid, "Unreleased"):
            release_version.notes("0.2.0", text)

    def test_rejects_an_indented_first_entry_without_a_category(self):
        text = "# Changelog\n\n## Unreleased\n\n## 0.2.0\n\n  - Missing category.\n"
        with self.assertRaisesRegex(Invalid, "must follow a change category heading"):
            release_version.release_version(manifest(), text)

    def test_returns_the_core_version_when_everything_agrees(self):
        self.assertEqual(release_version.release_version(manifest(), RELEASED), "0.2.0")

    def test_rejects_a_prerelease_core_version(self):
        with self.assertRaises(Invalid):
            release_version.release_version(manifest(core="0.2.0-dev"), RELEASED)

    def test_rejects_a_version_that_is_not_the_newest_section(self):
        with self.assertRaises(Invalid):
            release_version.release_version(manifest(core="0.1.0"), RELEASED)

    def test_rejects_a_release_without_a_version_section(self):
        with self.assertRaisesRegex(Invalid, "newest release section"):
            release_version.release_version(manifest(), "# Changelog\n\n## Unreleased\n")

    def test_rejects_a_section_without_entries(self):
        text = "# Changelog\n\n## Unreleased\n\n## 0.2.0\n\n### Added\n"
        with self.assertRaises(Invalid):
            release_version.release_version(manifest(), text)

    def test_rejects_entries_left_in_unreleased(self):
        text = RELEASED.replace("## Unreleased\n", "## Unreleased\n\n### Fixed\n\n- Not moved.\n")
        with self.assertRaises(Invalid):
            release_version.release_version(manifest(), text)

    def test_counts_indented_list_entries_in_both_release_checks(self):
        for spaces in range(4):
            entry = " " * spaces + "- A change."
            with self.subTest(spaces=spaces):
                released = RELEASED.replace("- A change.", entry)
                self.assertEqual(release_version.release_version(manifest(), released), "0.2.0")
                pending = RELEASED.replace("## Unreleased\n", f"## Unreleased\n\n### Added\n\n{entry}\n")
                with self.assertRaisesRegex(Invalid, "still has entries"):
                    release_version.release_version(manifest(), pending)

    def test_pending_list_entries_require_a_category_and_release(self):
        for entry in ("> - Pending", ">> 1. Pending", "-\tPending", "-\n  Pending", "* Pending", "+ Pending", "1. Pending",
                      "1) Pending", "10.\n    Pending", "*\n  Pending"):
            for category, reason in (("", "must follow a change category heading"), ("### Fixed\n\n", "still has entries")):
                text = RELEASED.replace("## Unreleased\n", f"## Unreleased\n\n{category}{entry}\n")
                with self.subTest(entry=entry, category=category), self.assertRaisesRegex(Invalid, reason):
                    release_version.release_version(manifest(), text)

    def test_ordered_marker_requires_one_to_nine_digits(self):
        for delimiter in (".", ")"):
            for digits, counts in ((0, False), (1, True), (2, True), (8, True), (9, True), (10, False)):
                entry = "1" * digits + delimiter + " Change."
                with self.subTest(entry=entry):
                    self.assertEqual(release_version.has_entries(entry), counts)

    def test_ordered_continuation_needs_the_marker_width_and_one_space(self):
        for indent, counts in ((3, False), (4, True), (5, True)):
            with self.subTest(indent=indent):
                entry = "10.\n" + " " * indent + "Change."
                self.assertEqual(release_version.has_entries(entry), counts)

    def test_trailing_empty_list_marker_is_not_an_entry(self):
        for marker in ("- ", "   - "):
            with self.subTest(marker=marker):
                released = RELEASED.replace("- A change.", marker)
                with self.assertRaisesRegex(Invalid, "has no entries"):
                    release_version.release_version(manifest(), released)
                pending = RELEASED.replace("## Unreleased\n", f"## Unreleased\n\n### Added\n\n{marker}\n")
                self.assertEqual(release_version.release_version(manifest(), pending), "0.2.0")

    def test_empty_marker_requires_an_indented_continuation(self):
        for spaces in range(4):
            marker = " " * spaces + "- "
            for next_line, counts in (("### Fixed", False), (" " * (spaces + 1) + "Outside", False),
                                      (" " * (spaces + 2) + "Actual change.", True)):
                body = f"{marker}\n\n{next_line}"
                with self.subTest(spaces=spaces, next_line=next_line):
                    released = RELEASED.replace("- A change.", body)
                    pending = RELEASED.replace("## Unreleased\n", f"## Unreleased\n\n### Added\n\n{body}\n")
                    if counts:
                        self.assertEqual(release_version.release_version(manifest(), released), "0.2.0")
                        with self.assertRaisesRegex(Invalid, "still has entries"):
                            release_version.release_version(manifest(), pending)
                    else:
                        with self.assertRaisesRegex(Invalid, "has no entries"):
                            release_version.release_version(manifest(), released)
                        self.assertEqual(release_version.release_version(manifest(), pending), "0.2.0")

    def test_indented_code_alone_is_not_a_release_entry(self):
        text = RELEASED.replace("- A change.", "    - Example.")
        with self.assertRaisesRegex(Invalid, "has no entries"):
            release_version.release_version(manifest(), text)

    def test_comments_are_preserved_but_cannot_supply_a_heading_or_entry(self):
        comment = "<!--\n## 0.9.0\n### Added\n- Example.\n-->"
        for indent in ("", "   "):
            with self.subTest(indent=indent):
                block = indent + comment
                text = RELEASED.replace("## Unreleased", f"{block}\n\n## Unreleased\n\n{block}")
                self.assertEqual(release_version.release_version(manifest(), text), "0.2.0")
                self.assertEqual(release_version.notes("0.3.0-dev", text), block)
                released = RELEASED.replace("- A change.", block)
                with self.assertRaisesRegex(Invalid, "has no entries"):
                    release_version.release_version(manifest(), released)
        with self.assertRaisesRegex(Invalid, "must follow a change category"):
            release_version.sections(RELEASED.replace("### Breaking changes", "<!--\n### Fixed\n-->"))

    def test_comment_only_items_do_not_count(self):
        for item in ("- <!-- hidden -->", "- <!-- a --> <!-- b -->", "-\n  <!-- hidden -->", "1. <!--\n   hidden\n   -->"):
            with self.subTest(item=item):
                self.assertFalse(release_version.has_entries(item))
                self.assertTrue(release_version.has_entries(item + "\n   Visible."))
        self.assertTrue(release_version.has_entries("- <!-- internal --> Visible."))

    def test_list_padding_before_indented_code(self):
        for padding in (4, 5, 6):
            for source in ("<!-- Fix -->", "[](/guide)"):
                with self.subTest(padding=padding, source=source):
                    item = "-" + " " * padding + source
                    self.assertEqual(release_version.has_entries(item), padding > 4)

    def test_empty_markup_and_whitespace_references(self):
        for item in ("- &#32;", "- &#x20;", "- &nbsp;", "- **&nbsp;**", "- <span></span>", "- ##",
                     "- <div><!-- draft\n  - placeholder\n  --></div>", "- <p><!--\n  ### hidden\n  --></p>",
                     '- <div title="<!-- fake -->"><!--\n  - draft\n  --></div>',
                     "- <div><!-- A --></div><div><!--\n  - draft\n  --></div>",
                     "- <div ><!--\n  - draft\n  --></div>",
                     "- <section><!-- draft --></section>", "- <ul></ul>", "- <blockquote></blockquote>", "- <blockquote><!-- draft --></blockquote>", "- <p></p>", "- <div><!-- draft --></div>", "- <wbr>", "- <WBR />", "- <label></label>", "- <font><!-- draft --></font>",
                     '- <data value="1">&nbsp;</data>',
                     '- <a href="/guide"></a>', "- <b><!-- TODO --></b>", "- <i></i>", "- <em></em>", "- <strong>&nbsp;</strong>",
                     "- ## ##", "- ## &#32; ###", "- ## <!-- draft --> ##",
                     '- <span class="note"></span>', "- <span title='a > b'>&nbsp;</span>",
                     "- <SPAN data-id=1 hidden />"):
            with self.subTest(item=item):
                with self.assertRaisesRegex(Invalid, "has no entries"):
                    release_version.release_version(manifest(), RELEASED.replace("- A change.", item))
                pending = RELEASED.replace("## Unreleased", f"## Unreleased\n\n### Fixed\n\n{item}")
                self.assertEqual(release_version.release_version(manifest(), pending), "0.2.0")
                self.assertTrue(release_version.has_entries(item + " Fix"))
        for item in ("- &amp;", "- &#33;", "- &lt;br&gt;", "- <span>Fix</span>", "- <b>Fix</b>", "- <em>Fix</em>", '- <a href="/">Fix</a>', "- #123",
                     "- ## C#", "- ## #123", "- ## # Fix ###", '- <span class="note">Fix</span>',
                     "- <span broken=>", "- <spanish>", "- <blockquote>Fix</blockquote>", "- <p>Fix</p>", "- <div>Fix</div>", "- <wbr broken=>", "- <label>Fix</label>",
                     "- <font>Fix</font>", '- <data value="1">Fix</data>'):
            with self.subTest(item=item):
                self.assertEqual(release_version.release_version(manifest(), RELEASED.replace("- A change.", item)), "0.2.0")
                pending = RELEASED.replace("## Unreleased", f"## Unreleased\n\n### Fixed\n\n{item}")
                with self.assertRaisesRegex(Invalid, "still has entries"):
                    release_version.release_version(manifest(), pending)

    def test_heading_cannot_complete_inline_markup_in_another_block(self):
        self.assertFalse(release_version.has_entries('- [](/guide\n  "Fix")'))
        for item in ('- ## [](/guide\n  "Fix")', '- [](/guide\n  ## "Fix")',
                     '- ## <span title="x\n  Fix"></span>'):
            with self.subTest(item=item):
                self.assertEqual(release_version.release_version(manifest(), RELEASED.replace("- A change.", item)), "0.2.0")
                pending = RELEASED.replace("## Unreleased", f"## Unreleased\n\n### Fixed\n\n{item}")
                with self.assertRaisesRegex(Invalid, "still has entries"):
                    release_version.release_version(manifest(), pending)

    def test_html_blocks_keep_literal_markdown_until_a_blank_line(self):
        link = '[](/guide "Fix timeout")'
        for wrapper in ("div", "p", "blockquote"):
            for gap in ("", "\n  ", "\n\n  "):
                item = f"- <{wrapper}>{gap}{link}\n  </{wrapper}>"
                with self.subTest(item=item):
                    visible = gap != "\n\n  "
                    self.assert_entry_visibility(item, visible)
        self.assertFalse(release_version.has_entries(f"- <span>{link}</span>"))
        self.assertFalse(release_version.has_entries("- <div>\n  &nbsp;<!-- draft -->\n  </div>"))

    def test_raw_text_keeps_the_enclosing_markdown_context(self):
        for tag in ("style", "script"):
            for gap in ("", "\n  ", "\n\n  "):
                raw = f"<{tag}>{gap}hidden</{tag}>"
                with self.subTest(raw=raw):
                    self.assert_entry_visibility(f"- <span>{raw}</span> []()", False)
                    self.assert_entry_visibility(f"- <br>{raw} [](/guide)", False)
                    self.assert_entry_visibility(f"- <span>{raw}</span> [Fix](/guide)", True)
            self.assert_entry_visibility(f"- <div><{tag}>hidden</{tag}>\n  []()\n  </div>", True)

    def test_paragraph_after_multiline_inline_element(self):
        for tag in ("script", "style"):
            item = f"- <span><{tag}>\n  hidden</{tag}></span>"
            self.assert_entry_visibility(item + "\nActual fix", True)
            self.assert_entry_visibility(item + "\n\nActual fix", False)
            for indent in (3, 4, 5):
                with self.subTest(tag=tag, indent=indent):
                    link = " " * (2 + indent) + "[](/ref)"
                    self.assert_entry_visibility(item + "\n" + link, False)
                    self.assert_entry_visibility(item + "\n\n" + link, indent >= 4)

    def test_raw_html_boundaries_in_release_and_pending_notes(self):
        for item, visible in (
            ("<div>Example<script>\n\n- hidden\n</script></div>", False),
            ("<div>Example<style>\n\n- hidden\n</style></div>", False),
            ("<div>\n- hidden\n</div>", False),
            ("<div>\n\n- Fix", True),
            ("- <div>\n  1. <br>\n  </div>", True),
            ("- <div>\n  > <br>\n  </div>", True),
            ("<div>\n<pre>\n\n- example\n</pre>\n</div>", False),
            ("- <div>\n  <pre>\n\n  [](/guide)\n  </pre>\n  </div>", True),
            ("- <div>\n  \u00a0\n  [](/guide)\n  </div>", True),
            ("- <div>\n  \t\n  [](/guide)\n  </div>", False),
            ("- <span>\n  [](/guide)\n  </span>", True),
            ("- <span>[](/guide)</span>", False),
            ("- &nbsp;\n  <span>\n  [](/guide)\n  </span>", False),
            ("- <!--\n  <div>\n  -->\n  [](/guide)", False),
            ("- <div><!-- draft\n\n  <div>--></div>", False),
            ("- <div><!-- draft\n\n  <div>-->[](/guide)</div>", True),
        ):
            with self.subTest(item=item):
                self.assert_entry_visibility(item, visible)

    def test_raw_text_after_block_comment(self):
        for comment in ("<!-- draft -->", "<!-- draft\n  -->"):
            for tag, text in (("script", "example()"), ("style", "p {}"), ("textarea", "<b></b>")):
                for prefix in ("", "<span></span>", "<br>"):
                    with self.subTest(comment=comment, tag=tag, prefix=prefix):
                        item = f"- {comment} {prefix}<{tag}>\n  {text}\n  </{tag}>"
                        self.assert_entry_visibility(item, tag == "textarea")

    def test_comment_closing_line_keeps_literal_markdown(self):
        link = '[](/guide "Fix timeout")'
        for comment in ("<!-- draft -->", "<!-- draft\n  -->"):
            self.assert_entry_visibility(f"- {comment} {link}", True)
            self.assert_entry_visibility(f"- {comment}\n  {link}", False)
            self.assert_entry_visibility(f"- {comment}", False)
            for suffix in ("<br>", "&nbsp;"):
                with self.subTest(comment=comment, suffix=suffix):
                    self.assert_entry_visibility(f"- {comment} {suffix} {link}", True)
                    self.assert_entry_visibility(f"- {comment} {suffix}\n  {link}", False)

    def test_standalone_tag_cannot_interrupt_a_paragraph(self):
        suffix = "\n  <span>\n  [](/guide)\n  </span>"
        self.assert_entry_visibility("- \u00a0" + suffix, False)
        # A block comment ends a paragraph. An inline comment leaves it open.
        self.assert_entry_visibility("- <!-- draft -->" + suffix, True)
        for tag in ("<br>", "<span></span>"):
            with self.subTest(tag=tag):
                self.assert_entry_visibility(f"- {tag}<!-- draft -->" + suffix, False)
        # Four spaces can start indented code only outside a paragraph.
        for indent in (3, 4, 5):
            with self.subTest(indent=indent):
                continuation = " " * indent + "[](/ref)"
                self.assert_entry_visibility("- &nbsp;\n  " + continuation + suffix, False)

    def assert_entry_visibility(self, item, visible):
        released = RELEASED.replace("- A change.", item)
        pending = RELEASED.replace("## Unreleased", f"## Unreleased\n\n### Fixed\n\n{item}")
        valid, invalid = (released, pending) if visible else (pending, released)
        self.assertEqual(release_version.release_version(manifest(), valid), "0.2.0")
        with self.assertRaises(Invalid):
            release_version.release_version(manifest(), invalid)

    def test_raw_text_visibility_across_blank_lines(self):
        for gap in ("", "\n", "\n\n"):
            for tag, body in (("pre", "<!-- draft\n" + gap + "  hidden -->"),
                              ("script", "example()"), ("style", "p { color: red }"),
                              ("textarea", "&nbsp;")):
                for content in ("", body):
                    item = f'- <{tag} title="a>b">\n{gap}  {content}\n  </{tag.upper()}>'
                    with self.subTest(item=item):
                        self.assert_entry_visibility(item, False)
                        self.assert_entry_visibility(item + " Fix", True)
        self.assert_entry_visibility("- <textarea><b></b></textarea>", True)
        self.assert_entry_visibility("- <pre><b></b></pre>", False)

    def test_blank_prefix_before_raw_element(self):
        for prefix in ("&nbsp;", "&#160;", "&#xA0;", "\u200b", "<span>&nbsp;",
                       "[]()", "&nbsp;[](/guide)", "` `", "*&nbsp;*", "[](/url '<script>')"):
            for tag in ("style", "script"):
                item = f"- {prefix}<{tag}>\n\n  hidden\n  </{tag}>"
                self.assert_entry_visibility(item, False)
                self.assert_entry_visibility(item + " Fix", True)
        reference = "- [][guide]<style>\n\n  hidden\n  </style>"
        self.assert_entry_visibility(reference, True)
        self.assert_entry_visibility(reference + "\n\n[guide]: /guide", False)
        self.assert_entry_visibility("- &amp;<style>\n\n  hidden\n  </style>", True)

    def test_hidden_raw_text_in_html_wrapper(self):
        for tag in ("style", "script"):
            # Inside a wrapper, four spaces do not turn the tag into a code block.
            for prefix in ("", "\n  ", "\n     ", "\n      ", "\n       "):
                for gap in ("", "  \n", "  \n  \n"):
                    item = f"- <div>{prefix}<{tag}>\n{gap}  hidden\n  </{tag}>\n  </div>"
                    with self.subTest(item=item):
                        self.assert_entry_visibility(item, False)
                        self.assert_entry_visibility(item + " Fix", True)
            self.assert_entry_visibility(f'- <div title="<{tag}>">\n\n  Fix', True)
            self.assert_entry_visibility(f'- <div>&nbsp;<{tag}\n  title="a>b">\n\n  hidden\n  </{tag}></div>', False)
            self.assert_entry_visibility(f"- <div><{tag}>\n\n  hidden\n  </{tag} >\n\n  [](/guide)", False)

    def test_raw_text_after_quoted_attributes(self):
        for tag in ("script", "style"):
            for opening in (f'<div\n  title="x"><{tag}>', f'<div>\n  <{tag} title="</{tag}>">',
                            f'<div>\n  <{tag}\n  title="</{tag}>">'):
                item = f"- {opening}\n\n  hidden\n  </{tag}></div>"
                with self.subTest(item=item):
                    self.assert_entry_visibility(item, False)
                    self.assert_entry_visibility(item + " Fix", True)

    def test_whitespace_before_raw_element_closing_angle(self):
        for tag, body in (("textarea", " "), ("script", "hidden"), ("style", "hidden")):
            for gap in ("", " ", "\t"):
                item = f"- <{tag}>{body}</{tag}{gap}>"
                with self.subTest(item=item):
                    self.assert_entry_visibility(item, False)
                    self.assert_entry_visibility(item + " Fix", True)

    def test_pre_closing_tag_inside_comment_is_an_example(self):
        for gap in ("", "\n", "\n\n"):
            block = f"<div><pre><!--\n</pre>\n{gap}- example\n-->\n</pre></div>"
            with self.subTest(block=block):
                self.assert_entry_visibility(block, False)
                self.assert_entry_visibility(block + "\n\n- Fix", True)

    def test_comment_after_raw_closing_tag(self):
        for tag in ("pre", "textarea", "script", "style"):
            for gap in ("", "\n", "\n\n"):
                block = f"<div><{tag}></{tag}><!--\n{gap}- example\n-->\n</div>"
                with self.subTest(block=block):
                    self.assert_entry_visibility(block, False)
                    item = "- " + block.replace("\n", "\n  ")
                    self.assert_entry_visibility(item, False)
                    self.assert_entry_visibility(item + " Fix", True)

    def test_line_breaks_inside_raw_tags(self):
        # Blank lines end ordinary HTML wrappers. Raw tags may span them.
        gaps = (" ", "\n", "\n\n", "\n\n\n")
        for tag in ("script", "style", "pre", "textarea"):
            for before in gaps:
                for after in gaps:
                    block = f'<div><{tag}{before}title="x">hidden</{tag}{after}></div>'
                    with self.subTest(block=block):
                        text = RELEASED.replace("## 0.2.0", block + "\n\n## 0.2.0")
                        self.assertEqual(release_version.release_version(manifest(), text), "0.2.0")
                        item = "- " + block.replace("\n", "\n  ")
                        self.assert_entry_visibility(item, tag in ("pre", "textarea"))

    def test_items_without_visible_change_text(self):
        for item in ("- [](/guide)\n  --", "- [](/guide)\n  ---", "- [](/guide)\n  ===",
                     "- [](/guide)\n   ===", "- > [](/guide)\n  > ===",
                     "- **[](/guide)**\n<div>Outside.</div>", "- **[](/guide)**\n <div>Outside.</div>",
                     "- `\u200b`", "- `` ``", "- [`\u200b`](/guide)", "- ` \n  \u200b`",
                     "- \u034f", "- \u180b", "- `\u180c`", "- &#x180F;", "- \U000e007f",
                     "- \ufe0f", "- &#65039;", "- &#xE0100;", "- `\ufe0f`",
                     "- \u200b", "- &#8203;", "- &#x200B;", "- &ZeroWidthSpace;", "- **[&#8203;](/guide)**",
                     "- &shy;&zwj;&NoBreak;", "- \u2066&lrm;\u2069", "-     \u200b",
                     "- \\\n  <br>", "- <br>\\\n  &#8203;", "- [\\\n  <br>](/guide)",
                     "- [ref\n  label]: /guide", "- [][ref label]\n\n[ref\nlabel]: /guide",
                     "- **[<br>][]**\n\n[<br>]: /guide", "- **[<br>]**\n\n[<br>]: /guide",
                     "- [ref]:\n  /guide\nOutside.\n\n  Actual text.", "- [ref]:\n  /guide\n[other]: /next\n  Actual text.",
                     "- [ref]: /guide\n  \"title\"\nOutside.\n\n  Actual text.",
                     '- [ref]: /guide\n  "hi\n  <span>\n  there"', '- [ref]: /guide\n  "title"\n     <br>',
                     '- [ref]: /guide\n  "Title\n  #123 fixed"', '- [note]: /guide\n     "Title"',
                     '- [note]: /guide\n      "Title"', '- [note]: /guide\n       "Title"',
                     "- [**<!-- hidden -->**](/guide)", "- **[](/guide)***[](/guide)*",
                     "- *[](/a)**[](/b)***", "- **[](/a)*[](/b)***",
                     "- [**<br>**][guide]\n\n[guide]: /guide", "- **[__<br>__](/guide)**",
                     "- [note]:\n  /guide\nOutside.", '- [note]: /guide\n  "Title"\nOutside.',
                     "- [][note]\n\n[note]:\n  /guide", "- [note]:\n  /guide\n  [next]: /other",
                     '- [note]: /guide\n  "Title"\n  [next]: /other', '- [note]: /guide\n  "a\n  b"',
                     '- [note]: /guide "a\n  b"', "- **_<!-- hidden -->_**", "- **<!-- hidden -->**", "- **[](/guide)**", "- _[](/guide)_ **<br>**",
                     "- [note]:\n  /guide", '- [note]: /guide\n  "Title"', '- [note]:\n  /guide\n  "Title"',
                     "- > - <!-- hidden -->", "- <br> <!-- hidden -->", "- [](#note) <!-- hidden -->",
                     '- [](/guide "Step (")', "- [](<https://example.org/foo)>)", "- [](/guide 'Step )')",
                     "- [][guide]\n\n[guide]: /guide", '- [](/guide\n  "title")',
                     "- [][guide] <!-- hidden -->\n\n[guide]: /guide",
                     '- [](/guide\n  "title") <!-- hidden -->', "- [<!-- hidden -->](/guide)", "- [<br>](/guide)",
                     "- > - <br>\n  > - [note]: /guide",
                     '- > [](/guide\n  "Fix")', '- > [](/guide\n"Fix")', '- [](/guide\n"Fix")',
                     "- [](<foo Fix>)", "- [][guide]\n\nDetails\n\n[guide]: /guide",
                     "- [][guide]\n\n> [guide]: /guide", "- [][guide]\n\n>> [guide]: /guide", "> Outside.",
                     "- [][Guide]\n\n[guide]: /a(b)", "- [](foo(bar))", "- [](<https://example.org/x(y)>)", "- > - <!--\n  >   hidden\n  >   -->",
                     "- > <!-- hidden -->", "- >> <!-- hidden -->", "- > <!--\n  > hidden\n  > -->",
                     "- [note]: https://example.org", '- [note]: /guide "Guide"', "- <br>", "- [](#note)",
                     "<!--\n--> <!--\n- Hidden.\n-->", "- -", "-\n  -", "- - <!-- hidden -->",
                     "-\n  - <!-- hidden -->", "1. <!--\n   --> <!--\n   hidden\n   -->"):
            with self.subTest(item=item):
                released = RELEASED.replace("- A change.", item)
                with self.assertRaisesRegex(Invalid, "has no entries"):
                    release_version.release_version(manifest(), released)
                pending = RELEASED.replace("## Unreleased", f"## Unreleased\n\n### Added\n\n{item}")
                self.assertEqual(release_version.release_version(manifest(), pending), "0.2.0")

    def test_visible_item_text_counts_in_both_sections(self):
        for item in ("- [Fix](/guide)\n  --", "- [Fix](/guide)\n  ---", "- [Fix](/guide)\n  ===",
                     "- [](/guide)\n===", "- [](/guide)\n ===", "- [](/guide)\n --", "- > [](/guide)\n  ===",
                     "- **[](/guide)**\n  <div>Inside.</div>", "- **[](/guide)**\n<span>Inside.</span>",
                     "- `&#8203;`", "- ``<br>``", "- `\u200bFix`", "- `\u200b``", "- `` `",
                     "- Fix\u034f", "- \u180bFix", "- `&#x180F;`",
                     "- Fix\ufe0f", "- \u2705&#65039;", "- ` ` Fix",
                     "- \u200bFix", "- &#8203;Fix", "- &ZeroWidthSpace;Fix", "- [Fix\u200b](/guide)",
                     "- \u2066Fix\u2069", "- <b\u200br>", "-     &#8203;",
                     "- \\\n  Fix", "- Fix\\\n  <br>", "- \\", "- \\\\\n  <br>", "- &#92;\n  <br>",
                     "- [ref\n  label]: /guide\n  x", "- [x][ref label]\n\n[ref\nlabel]: /guide",
                     "- **[<br>][]**", "- **[<br>]**", "- **[<br>x][]**\n\n[<br>x]: /guide",
                     "- [ref]:\n  /guide\n  Inside.\n\n  Actual text.", "- [ref]:\n  /guide\n  [other]: /next\n  Actual text.",
                     "- [ref]:\n  /guide\n      <!-- hidden -->", '- [ref]: /guide\n  "title"\n      <br>',
                     '- [ref]: /guide\n  "title"\n       <br>', '- [ref]: /guide\n  "hi\n  <div>\n  there"',
                     '- [ref]: /guide\n  "Title\n  # more"', '- [note]: /guide\n\n      "Title"',
                     '- [note]: /guide\n      <!-- hidden -->', '- [note]: /guide\n      "Title" x',
                     "- [**<!-- hidden -->x**](/guide)", "- **[](/guide)***[x](/guide)*",
                     "- [**<br>**][missing]", "- *[](/a)**[](/b)*", "- [**[](/a)**](/url)",
                     '- [note]: /guide\n  <!-- hidden --> "Title"', "- [note]: /guide\n  <!-- hidden --> [next]: /other",
                     "- [][note] x\n\n[note]:\n  /guide", "- [note]:\n  /guide\n  [next]: /other\n  x",
                     '- [note]: /guide\n  "Title"\n  [next]: /other\n  x', '- [note]: /guide\n  "a\n  b"\n  x',
                     '- [note]: /guide "a\n  b" x', '- [note]: /guide\n  "unclosed',
                     "- **<!-- hidden -->x**", "- **[x](/guide)**", "- **[](/guide)** x",
                     "- [note]:\n  /guide\n  x", '- [note]: /guide\n  "Title"\n  x',
                     "- > <!--\n  Visible.", "- > > <!--\n  > Visible.", "- > - <!--\n  > Visible.",
                     "- [<!-- a -->Visible<!-- b -->](/guide)", "- <br> [note]: Fix", "- [](/guide) [note]: Fix",
                     "- <!-- hidden --> [note]: Fix", '- [](/guide\n  > "Fix")',
                     "- [](<foo\n  Fix>)", "- [][guide]\n\nDetails\n[guide]: /guide",
                     "- [][guide]\n\n> Details\n> [guide]: /guide",
                     "- [ ]: Fix", "- [note]: /guide)", "- [note]: /guide(", "- [][missing]",
                     "- [][guide]\n\n- [guide]: /guide)", "- [](/guide\n  Visible.",
                     "- [](foo visible change)", "- [](foo(bar) text)", "- [](<foo> text)",
                     "- > - Visible.", "- [](foo(bar)) Visible.", "- [](unclosed", "- <br> <!-- hidden --> Visible.",
                     "- > Visible.", "- [Guide](/guide)", "- [note]: /guide\n  Visible.",
                     "- > <!-- note --> Visible.", "- <!-- note\n  --> Visible.", "-\n  <!-- note --> Visible.",
                     "1. <!-- a\n   --> <!-- b --> Visible.", "- - <!-- hidden -->\n    Visible.",
                     "-\n  - <!-- hidden -->\n  Visible."):
            with self.subTest(item=item):
                released = RELEASED.replace("- A change.", item)
                self.assertEqual(release_version.release_version(manifest(), released), "0.2.0")
                self.assertEqual(release_version.notes("0.2.0", released), "### Breaking changes\n\n" + item)
                pending = RELEASED.replace("## Unreleased", f"## Unreleased\n\n### Fixed\n\n{item}")
                with self.assertRaisesRegex(Invalid, "still has entries"):
                    release_version.release_version(manifest(), pending)

    def test_comments_and_fences_do_not_open_inside_each_other(self):
        for example in ("<!--\n```\n-->", "```\n<!--\n```", "<!-- hidden -->"):
            with self.subTest(example=example):
                text = RELEASED.replace("- A change.", example + "\n- A change.")
                self.assertEqual(release_version.release_version(manifest(), text), "0.2.0")

    def test_fenced_examples_do_not_count_as_entries_or_headings(self):
        for marker in ("`", "~"):
            example = "\n".join([
                "  " + marker * 4 + "text",
                marker * 3,
                "## Example",
                "  - Example.",
                marker * 4 + " trailing text",
                "### Example category",
                marker * 5,
            ])
            with self.subTest(marker=marker):
                released = RELEASED.replace("- A change.", example)
                with self.assertRaisesRegex(Invalid, "has no entries"):
                    release_version.release_version(manifest(), released)
                pending = RELEASED.replace("## Unreleased\n", f"## Unreleased\n\n{example}\n")
                self.assertEqual(release_version.release_version(manifest(), pending), "0.2.0")
                with_entry = released.replace(example, example + "\n\n   - Actual change.")
                self.assertEqual(release_version.release_version(manifest(), with_entry), "0.2.0")
                self.assertIn(example, release_version.notes("0.2.0", with_entry))

    def test_fenced_item_requires_visible_content(self):
        for marker in ("~~~", "```"):
            for content, visible in (("", False), ("   ", False), ("\u200b", False),
                                     ("x", True), ("&#8203;", True), ("\\", True)):
                item = f"- {marker}roc\n  {content}\n  {marker}"
                released = RELEASED.replace("- A change.", item)
                pending = RELEASED.replace("## Unreleased", f"## Unreleased\n\n### Added\n\n{item}")
                with self.subTest(item=item):
                    valid, invalid = (released, pending) if visible else (pending, released)
                    self.assertEqual(release_version.release_version(manifest(), valid), "0.2.0")
                    with self.assertRaises(Invalid):
                        release_version.release_version(manifest(), invalid)

    def test_list_item_fence_keeps_adjacent_releases_separate(self):
        for indent in ("", "   "):
            opening = indent + "- ```text"
            content = indent + "  example"
            for closing in ("", "\n" + indent + "  ```"):
                entry = opening + "\n" + content + closing
                text = RELEASED.replace("- A change.", entry)
                with self.subTest(indent=indent, closing=closing):
                    self.assertEqual(release_version.release_version(manifest(), text), "0.2.0")
                    self.assertEqual(release_version.notes("0.2.0", text), "### Breaking changes\n\n" + entry)
                    self.assertEqual(release_version.notes("0.1.0", text), "### Added\n\n- The first release.")

    def test_fence_in_parent_list_item_after_a_nested_item(self):
        empty_items = ["- Parent\n-" + space for space in ("", " ", "  ", "   ", "    ", "     ", "\t")]
        for items in ["- Parent\n  - Child", "- - Child", *empty_items]:
            entry = items + "\n\n  ```text\n  Example.\n    ```"
            text = RELEASED.replace("- A change.", entry)
            with self.subTest(items=items):
                self.assertEqual(release_version.notes("0.2.0", text), "### Breaking changes\n\n" + entry)
                self.assertEqual(release_version.notes("0.1.0", text), "### Added\n\n- The first release.")

    def test_thematic_break_does_not_start_a_list_around_a_fence(self):
        for rule in ("* * *", "  - - -", "___"):
            example = rule + "\n\n  ```text\n## Example\n  - Example.\n  ```"
            text = RELEASED.replace("- A change.", example)
            with self.subTest(rule=rule):
                with self.assertRaisesRegex(Invalid, "has no entries"):
                    release_version.release_version(manifest(), text)
                self.assertEqual(release_version.notes("0.2.0", text), "### Breaking changes\n\n" + example)

    def test_preserves_indented_code_before_a_category(self):
        example = "    - Example."
        text = RELEASED.replace("## Unreleased\n", f"## Unreleased\n\n{example}\n")
        self.assertEqual(release_version.release_version(manifest(), text), "0.2.0")
        self.assertEqual(release_version.notes("0.3.0-dev", text), example)

    def test_rejects_a_prerelease_integration(self):
        with self.assertRaises(Invalid):
            release_version.release_version(manifest(integration="0.1.0-dev"), RELEASED)

    def test_ignores_integrations_that_are_not_released(self):
        test_only = manifest(integration="0.1.0-dev", package_root="tests/platform-package/integration/main.roc")
        self.assertEqual(release_version.release_version(test_only, RELEASED), "0.2.0")


if __name__ == "__main__":
    unittest.main()
