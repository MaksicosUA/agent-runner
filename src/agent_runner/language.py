"""Is a text Russian or Ukrainian? Told by the letters that only one of the two alphabets has.

Messages come in both, and a note must stay in the language of its message. The projects and the headings
around it are Ukrainian, so the model sometimes answers in Ukrainian to a Russian message.
"""

from typing import Literal

Language = Literal["Russian", "Ukrainian"]

_ONLY_RUSSIAN = frozenset("ыэъё")
_ONLY_UKRAINIAN = frozenset("іїєґ")
MIN_LETTERS = 2
MAIN_SHARE = 3  # the main language has at least this many times more letters of its own


def main_language(text: str) -> Language | None:
    """None for a short text, an even mix or any other language: then nobody should insist on one."""
    text = text.casefold()
    russian = sum(letter in _ONLY_RUSSIAN for letter in text)
    ukrainian = sum(letter in _ONLY_UKRAINIAN for letter in text)
    if russian >= max(MIN_LETTERS, MAIN_SHARE * ukrainian):
        return "Russian"
    if ukrainian >= max(MIN_LETTERS, MAIN_SHARE * russian):
        return "Ukrainian"
    return None
