"""The skills profile note: loading, the personal-data check and skill note links.

The profile and the task's context notes are the only text about the user that reaches the model, so both
are checked before every run. The check is a guard against obvious contact data (e-mail, phone, links,
handles, account numbers), not a proof that the text is anonymous; the notes themselves must be written
without personal data.

Errors name the kind of problem and the table row, never the text: profile and context-note content must
not reach journals.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
import re
import unicodedata

from .domain import Skill, SkillsProfile
from .errors import ProfileError, VaultError
from .interfaces import VaultGateway

MAX_PROFILE_CHARS = 64 * 1024
MAX_CONTEXT_NOTE_CHARS = 16 * 1024
MAX_SKILLS = 100
MAX_SKILL_NAME = 60  # agent-output.schema.json $defs.skills maxLength
SKILLS_HEADING = "навички"
GOALS_HEADING = "цілі"
CONSTRAINTS_HEADING = "обмеження пошуку"
TABLE_HEADER = ("навичка", "рівень", "нотатка")
# Note states knowledge-service accepts as a link target; invalid notes would fail `create`.
LINKABLE_STATES = frozenset({"registered", "draft", "legacy", "archived"})

EMPTY_PROFILE = SkillsProfile(skills=(), goals="", search_constraints="")


@dataclass(frozen=True, slots=True)
class ContextNote:
    """One extra note about the user, read-only and checked like the profile.

    `name` is the note's file stem, the heading it gets in the model's context; `text` is its body.
    """

    name: str
    text: str


_PERSONAL_DATA = (
    ("email", re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")),
    ("link", re.compile(r"(?i)\b(?:https?://|www\.)\S+|\b[\w-]+\.(?:com|org|net|io|dev|me|ua)/\S*")),
    ("handle", re.compile(r"(?<![\w.@])@[A-Za-z0-9_]{3,}")),
    ("phone", re.compile(r"\+\d[\d ().-]{7,}\d|\(?\b0\d{2}\)?[ .-]?\d{3}[ .-]?\d{2}[ .-]?\d{2}\b")),
    ("number", re.compile(r"\b\d{10,}\b|\b\d{4}(?:[ -]\d{4}){3}\b")),
    ("iban", re.compile(r"\b[A-Z]{2}\d{2} ?(?:[A-Z]{4} ?)?\d{4}(?: ?\d{2,4}){2,6}\b")),
)
_HEADING = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t#]*$")
_CELL_SPLIT = re.compile(r"(?<!\\)\|")
_DELIMITER_CELL = re.compile(r"^:?-{3,}:?$")
_WIKILINK_CELL = re.compile(r"^\[\[(?P<target>[^\[\]|#^\r\n]+)(?:\|[^\[\]\r\n]+)?\]\]$")
_SKILL_NAME = re.compile(r"^[^\[\]{}<>|#\\`\r\n]+$")


def load_profile(vault: VaultGateway, path: str | None) -> SkillsProfile:
    """Read, check and parse the profile note. A task without a profile gets an empty one."""
    if path is None:
        return EMPTY_PROFILE
    try:
        body = vault.read_note(path)
    except VaultError as error:
        raise ProfileError(f"cannot read the skills profile ({error.code})", code="profile_unavailable") from None
    check_personal_data(body)
    return parse_profile(body)


def load_context_notes(vault: VaultGateway, paths: Sequence[str]) -> tuple[ContextNote, ...]:
    """Read the task's extra notes about the user, in the order the task lists them.

    They get the same personal-data check as the profile. No message names a path or repeats a note.
    """
    notes: list[ContextNote] = []
    for path in paths:
        try:
            body = vault.read_note(path)
        except VaultError as error:
            raise ProfileError(f"cannot read a context note ({error.code})", code="profile_unavailable") from None
        if len(body) > MAX_CONTEXT_NOTE_CHARS:
            raise ProfileError("a context note is larger than 16 KiB", code="profile_invalid")
        found = personal_data_kinds(body)
        if found:
            raise ProfileError(
                f"a context note contains personal data: {', '.join(found)}", code="profile_personal_data"
            )
        notes.append(ContextNote(name=PurePosixPath(path).stem, text=body.strip()))
    return tuple(notes)


def personal_data_kinds(text: str) -> list[str]:
    """The kinds of contact data found in the text; the values themselves are never returned."""
    return [kind for kind, pattern in _PERSONAL_DATA if pattern.search(text)]


def check_personal_data(text: str) -> None:
    """Raise ProfileError naming the kinds of contact data found; the values are never repeated."""
    found = personal_data_kinds(text)
    if found:
        raise ProfileError(f"the skills profile contains personal data: {', '.join(found)}", code="profile_personal_data")


def parse_profile(body: str) -> SkillsProfile:
    if len(body) > MAX_PROFILE_CHARS:
        raise ProfileError("the skills profile is too large")
    if "\x00" in body:
        raise ProfileError("the skills profile contains a NUL character")
    sections = _sections(body)
    if SKILLS_HEADING not in sections:
        raise ProfileError("the skills profile has no 'Навички' section")
    skills = _skills(sections[SKILLS_HEADING])
    return SkillsProfile(
        skills=skills,
        goals=_text(sections.get(GOALS_HEADING, [])),
        search_constraints=_text(sections.get(CONSTRAINTS_HEADING, [])),
    )


def find_skill(profile: SkillsProfile, name: str) -> Skill | None:
    """The profile skill with this name, compared after NFC, case folding and whitespace collapsing.

    A name wins over another skill's alias, so an alias can never hide a skill of its own.
    """
    key = skill_key(name)
    for skill in profile.skills:
        if skill_key(skill.name) == key:
            return skill
    for skill in profile.skills:
        if any(skill_key(alias) == key for alias in skill.aliases):
            return skill
    return None


def skill_key(name: str) -> str:
    return " ".join(unicodedata.normalize("NFC", name).casefold().split())


def resolve_skill_links(
    profile: SkillsProfile, notes: Mapping[str, str], obsidian_prefix: Sequence[str],
) -> tuple[SkillsProfile, tuple[str, ...]]:
    """Keep a skill's note link only if it resolves to one linkable note, rewritten to the canonical form.

    `notes` maps Vault-relative paths to knowledge-service note states. The canonical form is the
    Obsidian-root path without `.md`, the form `audit` accepts without a warning, and it resolves exactly,
    so a later note with the same file name cannot change its target. Returns the profile and the names of
    skills whose link was dropped, for the digest.
    """
    prefix = tuple(obsidian_prefix)
    skills: list[Skill] = []
    unlinked: list[str] = []
    for skill in profile.skills:
        if skill.note_link is None:
            skills.append(skill)
            continue
        target = _resolve(skill.note_link, notes, prefix)
        if target is None:
            unlinked.append(skill.name)
            skills.append(replace(skill, note_link=None))
        else:
            name = PurePosixPath(target)
            skills.append(replace(skill, note_link="/".join((*prefix, *name.parts[:-1], name.stem))))
    return replace(profile, skills=tuple(skills)), tuple(unlinked)


# --- parsing ----------------------------------------------------------------------------------------


def _sections(body: str) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {}
    current: list[str] | None = None
    fence: str | None = None
    for line in body.splitlines():
        stripped = line.strip()
        if fence is not None:
            if stripped.startswith(fence):
                fence = None
            if current is not None:
                current.append(line)
            continue
        if stripped.startswith(("```", "~~~")):
            fence = stripped[:3]
        match = _HEADING.match(stripped) if fence is None else None
        if match is not None:
            if len(match.group(1)) == 2:
                key = skill_key(match.group(2))
                if key in sections:
                    raise ProfileError("the skills profile repeats a section heading")
                current = sections[key] = []
            elif len(match.group(1)) == 1:
                current = None
            elif current is not None:
                current.append(line)
            continue
        if current is not None:
            current.append(line)
    return sections


def _skills(lines: list[str]) -> tuple[Skill, ...]:
    rows = [line.strip() for line in lines if line.strip().startswith("|")]
    if len(rows) < 2:
        raise ProfileError("the 'Навички' section has no skills table")
    header = tuple(skill_key(cell) for cell in _cells(rows[0]))
    if header != TABLE_HEADER:
        raise ProfileError("the skills table must have the columns Навичка | Рівень | Нотатка")
    if not all(_DELIMITER_CELL.match(cell.strip()) for cell in _cells(rows[1])):
        raise ProfileError("the skills table has no delimiter row")
    skills: list[Skill] = []
    seen: set[str] = set()
    for number, row in enumerate(rows[2:], 1):
        cells = _cells(row)
        if len(cells) != 3:
            raise ProfileError(f"skills table row {number}: expected 3 cells")
        name, level, note = (cell.replace("\\|", "|").strip() for cell in cells)
        name = " ".join(unicodedata.normalize("NFC", name).split())
        if not name or len(name) > MAX_SKILL_NAME or not _SKILL_NAME.match(name):
            raise ProfileError(f"skills table row {number}: invalid skill name")
        if skill_key(name) in seen:
            raise ProfileError(f"skills table row {number}: duplicate skill")
        seen.add(skill_key(name))
        link = None
        if note:
            match = _WIKILINK_CELL.match(note)
            if match is None:
                raise ProfileError(f"skills table row {number}: the note cell must be empty or one wikilink")
            link = match.group("target").strip()
        skills.append(Skill(name=name, level=" ".join(level.split()), note_link=link))
    if not skills:
        raise ProfileError("the skills table is empty")
    if len(skills) > MAX_SKILLS:
        raise ProfileError("the skills table has too many rows")
    return tuple(skills)


def _cells(row: str) -> list[str]:
    row = row.strip()
    if row.startswith("|"):
        row = row[1:]
    if row.endswith("|") and not row.endswith("\\|"):
        row = row[:-1]
    return _CELL_SPLIT.split(row)


def _text(lines: list[str]) -> str:
    return "\n".join(lines).strip()


# --- link resolution (mirrors knowledge-service LinkResolver for wikilinks) -------------------------


def _resolve(target: str, notes: Mapping[str, str], prefix: tuple[str, ...]) -> str | None:
    if target.startswith(("/", "./", "../")):
        return None  # root-absolute and note-relative forms resolve differently per note
    parts = tuple(target.split("/"))
    if any(part in {"", ".", ".."} or part.startswith(".") for part in parts) or "\\" in target:
        return None
    if prefix and parts[: len(prefix)] == prefix:
        found = _exact("/".join(parts[len(prefix):]), notes)
    elif len(parts) > 1:
        found = _exact(target, notes)
    else:
        key = unicodedata.normalize("NFC", target).casefold()
        matches = [
            path for path in notes
            if key in {_folded(PurePosixPath(path).name), _folded(PurePosixPath(path).name.removesuffix(".md"))}
        ]
        found = matches[0] if len(matches) == 1 else None
    if found is None or notes[found] not in LINKABLE_STATES or not found.lower().endswith(".md"):
        return None
    return found


def _exact(path: str, notes: Mapping[str, str]) -> str | None:
    if not path:
        return None
    if path in notes:
        return path
    markdown = path + ".md"
    return markdown if markdown in notes and not path.lower().endswith(".md") else None


def _folded(value: str) -> str:
    return unicodedata.normalize("NFC", value).casefold()
