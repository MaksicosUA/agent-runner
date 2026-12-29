"""Which language is a text in: Russian, Ukrainian, German or English?

A note must stay in the language of its message. The projects and the headings around it are Ukrainian, so the
model sometimes answers in Ukrainian to a message in another language.

Russian and Ukrainian are told by the letters that only one of the two alphabets has, German and English by
frequent words that the other one does not use.
"""

import re
from typing import Literal

Language = Literal["Russian", "Ukrainian", "German", "English"]

MIN_SIGNS = 2
MAIN_SHARE = 3  # the main language has at least this many times more signs than the other one

_CYRILLIC = re.compile(r"[а-яёіїєґ]")
_LATIN = re.compile(r"[a-zäöüß]")
_LATIN_WORD = re.compile(r"[a-zäöüß]+")
_ONLY_RUSSIAN = re.compile(r"[ыэъё]")
_ONLY_UKRAINIAN = re.compile(r"[іїєґ]")
_GERMAN = frozenset(
    "der das den dem ein eine einen einer und ist sind nicht ich wir mit für auf zu dass soll sollte auch wenn "
    "oder werden wird kann von nach bei aus wie noch nur damit aber mir mich uns".split())
_ENGLISH = frozenset(
    "the and is are of to that this it for with we you should would can be have from when if my our not "
    "or but they there which then into want need".split())


def main_language(text: str) -> Language | None:
    """None for a short text, an even mix or any other language: then nobody should insist on one."""
    text = text.casefold()
    # Technical terms stay in Latin letters, so a third of Cyrillic letters is enough for a Cyrillic text.
    if 2 * len(_CYRILLIC.findall(text)) >= len(_LATIN.findall(text)):
        return _main("Russian", len(_ONLY_RUSSIAN.findall(text)), "Ukrainian", len(_ONLY_UKRAINIAN.findall(text)))
    words = _LATIN_WORD.findall(text)
    return _main("German", sum(word in _GERMAN for word in words), "English", sum(word in _ENGLISH for word in words))


def _main(one: Language, signs: int, other: Language, other_signs: int) -> Language | None:
    if signs >= max(MIN_SIGNS, MAIN_SHARE * other_signs):
        return one
    if other_signs >= max(MIN_SIGNS, MAIN_SHARE * signs):
        return other
    return None
