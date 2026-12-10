"""A3-6: neutralization of untrusted text. The Markdown-level proof is in test_answer (knowledge-service parser)."""

import unittest

from agent_runner.sanitize import ELLIPSIS, clean_inline, clean_prose, clean_title


class CleanTitleTests(unittest.TestCase):
    def test_plain_title_is_kept(self):
        self.assertEqual(clean_title("LangGraph Platform 1.0", 120), "LangGraph Platform 1.0")

    def test_link_and_template_characters_are_removed(self):
        self.assertEqual(clean_title("[[Secret]] {{date}} <b>x</b> a|b", 120), "Secret date b x /b a b")

    def test_tags_and_comments(self):
        self.assertEqual(clean_title("#ad C# 13 %%hidden%%", 120), "ad C# 13 %hidden%")

    def test_controls_bidi_and_zero_width(self):
        self.assertEqual(clean_title("a‮b​c\x07d\ttab nbsp", 120), "abcd tab nbsp")

    def test_lone_surrogate_is_dropped(self):
        self.assertEqual(clean_title("ok\ud800", 120), "ok")

    def test_newlines_become_spaces(self):
        self.assertEqual(clean_title("one\ntwo\r\nthree four", 120), "one two three four")

    def test_length_limit(self):
        result = clean_title("x" * 200, 120)
        self.assertEqual(len(result), 120)
        self.assertTrue(result.endswith(ELLIPSIS))

    def test_only_markup_gives_empty(self):
        self.assertEqual(clean_title("[[]] <> {}", 120), "")


class CleanInlineTests(unittest.TestCase):
    def test_brackets_and_backslashes_are_escaped(self):
        self.assertEqual(clean_inline("[[x]] ![img](http://e/x.png)", 200), r"\[\[x\]\] !\[img\](http://e/x.png)")

    def test_existing_backslash_cannot_cancel_an_escape(self):
        self.assertEqual(clean_inline(r"\[[x]]", 200), r"\\\[\[x\]\]")

    def test_html_and_templater(self):
        self.assertEqual(clean_inline("<img src=x onerror=y> <% tp %>", 200), "&lt;img src=x onerror=y> &lt;% tp %>")

    def test_doubled_characters(self):
        self.assertEqual(clean_inline("{{a}} %%b%% {{{c}}}", 200), r"{\{a}\} %\%b%\% {\{\{c}\}\}")

    def test_tags_and_headings(self):
        self.assertEqual(clean_inline("#tag (#x) C# F#", 200), r"\#tag (\#x) C# F#")

    def test_one_line(self):
        self.assertEqual(clean_inline("a\n\nb", 200), "a b")

    def test_cut_happens_before_escaping(self):
        result = clean_inline("[" * 50, 10)
        self.assertEqual(result, "\\[" * 9 + ELLIPSIS)


class CleanProseTests(unittest.TestCase):
    def test_paragraphs_are_kept_and_lines_joined(self):
        self.assertEqual(clean_prose("one\ntwo\n\n\nthree", 500), "one two\n\nthree")

    def test_fake_section_heading(self):
        self.assertEqual(clean_prose("text\n\n## Джерела\n- [x](http://e)", 500), "text\n\n\\#\\# Джерела - \\[x\\](http://e)")

    def test_block_markers_at_paragraph_start(self):
        cases = {
            "> [!note] callout": r"\> \[!note\] callout",
            "- item": r"\- item",
            "+ item": r"\+ item",
            "* item": r"\* item",
            "---": r"\---",
            "___": r"\___",
            "```python": r"\```python",
            "~~~": r"\~~~",
            "1. first": r"1\. first",
            "12) first": r"12\) first",
            "    indented code": "indented code",
            "<div>": "&lt;div>",
            "2026 was a year": "2026 was a year",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(clean_prose(raw, 500), expected)

    def test_too_many_paragraphs_are_merged(self):
        text = "\n\n".join(f"p{n}" for n in range(1, 9))
        self.assertEqual(clean_prose(text, 500, max_paragraphs=3), "p1\n\np2\n\np3 p4 p5 p6 p7 p8")

    def test_length_limit_over_paragraphs(self):
        result = clean_prose("a" * 30 + "\n\n" + "b" * 30, 40)
        self.assertLessEqual(len(result), 40)
        self.assertTrue(result.endswith(ELLIPSIS))

    def test_empty(self):
        self.assertEqual(clean_prose(" \n\n​ ", 100), "")


if __name__ == "__main__":
    unittest.main()
