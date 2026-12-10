"""Neutralize untrusted text (model answers that repeat web pages) before it becomes Markdown in the Vault.

The output must be inert in Obsidian and in knowledge-service, whose parser is markdown-it CommonMark plus
Obsidian wikilinks. Inert means: no wikilink, embed, Markdown link or image, no HTML, no inline tag, no
Obsidian comment, no template variable, and no line that starts a block (heading, quote, callout, list,
code fence, table, thematic break). A link written by the model could point at a missing note
(knowledge-service then refuses the note with `missing_link`), at a URL no tool returned, or load a remote
image when the note is opened.

Three shapes:

- `clean_title` for one-line names that also go to YAML and file names: dangerous characters are removed,
  because backslash escapes would show up literally in YAML properties;
- `clean_inline` for one-line Markdown values (table cells): characters are escaped, nothing is lost;
- `clean_prose` for paragraphs: as `clean_inline`, single line breaks become spaces, paragraphs are kept,
  and a paragraph never starts a Markdown block.

Every shape first normalizes Unicode (NFC), drops control, format (bidi overrides, zero-width), surrogate,
private-use and unassigned characters, collapses whitespace and cuts to a length limit. The cut happens
before escaping, so it can never split an escape.
"""

import re
import unicodedata

ELLIPSIS = "…"

# Characters escaped with a backslash in Markdown text. `\` first, so existing backslashes cannot cancel ours.
_ESCAPED = frozenset("\\[]")
# A `#` that is not part of a word starts a heading or an Obsidian tag; `C#` stays as it is.
_HASH = re.compile(r"(?<!\w)#")
# A doubled character opens an Obsidian comment (%%), a template variable ({{ }}) or Templater; the second
# and every following one is escaped, so no two of them stand side by side.
_DOUBLED = re.compile(r"(?<=%)%|(?<=\{)\{|(?<=\})\}")
_TITLE_REMOVED = frozenset("[]{}<>|\\`")
# Markers that open a block (quote, callout, list, thematic break, code fence) when they start a line;
# escaped at the start of every paragraph. `#` and `<` are already escaped everywhere.
_BLOCK_START = re.compile(r"^(?:[>\-+*_]|`{3,}|~{3,}|\d{1,9}[.)])")
_SPACES = re.compile(r"[ \t]+")
_PARAGRAPH_BREAK = re.compile(r"\n[ \t]*\n\s*")


def clean_title(text: str, max_len: int) -> str:
    """One line without any Markdown syntax that could act: for note titles and source titles."""
    text = _flatten(_normalize(text))
    text = "".join(" " if ch in _TITLE_REMOVED else ch for ch in text)
    text = _HASH.sub("", text)
    text = re.sub(r"%{2,}", "%", text)
    return _cut(_SPACES.sub(" ", text).strip(), max_len)


def clean_inline(text: str, max_len: int) -> str:
    """One line of Markdown text with every active construct escaped."""
    return _escape(_cut(_flatten(_normalize(text)), max_len))


def clean_prose(text: str, max_len: int, *, max_paragraphs: int = 6) -> str:
    """Paragraphs of Markdown text. Paragraphs are separated by one blank line."""
    text = _normalize(text)
    paragraphs = [_flatten(part) for part in _PARAGRAPH_BREAK.split(text)]
    paragraphs = [part for part in paragraphs if part]
    if len(paragraphs) > max_paragraphs:
        paragraphs[max_paragraphs - 1:] = [" ".join(paragraphs[max_paragraphs - 1:])]
    budget = max_len
    kept: list[str] = []
    for part in paragraphs:
        if budget <= 0:
            break
        part = _cut(part, budget)
        budget -= len(part) + 2
        kept.append(_escape_block_start(_escape(part)))
    return "\n\n".join(kept)


# --- steps ------------------------------------------------------------------------------------------


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFC", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace(" ", "\n").replace(" ", "\n\n")
    out: list[str] = []
    for ch in text:
        if ch == "\n":
            out.append(ch)
            continue
        category = unicodedata.category(ch)
        if ch == "\t" or category == "Zs":
            out.append(" ")
        elif category[0] == "C" or category in ("Zl", "Zp"):
            continue
        else:
            out.append(ch)
    return "".join(out)


def _flatten(text: str) -> str:
    return _SPACES.sub(" ", text.replace("\n", " ")).strip()


def _cut(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    if max_len <= len(ELLIPSIS):
        return text[:max_len]
    return text[: max_len - len(ELLIPSIS)].rstrip() + ELLIPSIS


def _escape(text: str) -> str:
    text = "".join("\\" + ch if ch in _ESCAPED else ch for ch in text)
    text = _HASH.sub(r"\\#", text)
    text = _DOUBLED.sub(lambda match: "\\" + match.group(0), text)
    # `<` opens HTML, autolinks and Templater tags. An entity renders as the same character and stays inert.
    return text.replace("<", "&lt;")


def _escape_block_start(text: str) -> str:
    match = _BLOCK_START.match(text)
    if match is None:
        return text
    marker = match.group(0)
    if marker[0].isdigit():  # "1." -> "1\.": an escaped delimiter is not an ordered list
        return marker[:-1] + "\\" + marker[-1] + text[len(marker):]
    return "\\" + text
