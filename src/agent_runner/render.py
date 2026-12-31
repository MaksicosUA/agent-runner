"""Pure Markdown rendering for agent notes and run digests.

No file I/O, no clock, no Vault calls. Input texts are already cleaned by another stage.
"""

import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import PurePosixPath
from typing import Any

from .domain import (
    AgentItem,
    ArchiveOutcome,
    NoteDraft,
    RejectReason,
    RejectedItem,
    SkillsProfile,
    Task,
)

MAX_STEM = 100
FORBIDDEN_NAME_CHARS = '[]|#^/\\:*?"<>'

REJECT_LABELS = {
    RejectReason.UNKNOWN_SOURCE: "джерело не з результатів пошуку",
    RejectReason.DUPLICATE: "дубль уже знайденого",
    RejectReason.SCHEMA: "не пройшов перевірку формату",
    RejectReason.SKILL_NOT_IN_PROFILE: "навички немає в профілі",
    RejectReason.WEAK_SOURCE: "перше джерело — головна сторінка чи добірка",
    RejectReason.NOT_A_JOB: "сторінка про людину або список вакансій, а не вакансія",
    RejectReason.STALE: "усі джерела старші за вікно пошуку",
    RejectReason.LIMIT: "понад ліміт пунктів",
    RejectReason.NO_EVIDENCE: "немає опори в тексті користувача",
}


@dataclass(frozen=True, slots=True)
class RunContext:
    task: Task
    run_id: str
    model: str
    day: date
    profile: SkillsProfile


@dataclass(frozen=True, slots=True)
class RunStats:
    turns: int
    searches: int
    tokens_in: int
    tokens_out: int
    duration_s: int


class NameRegistry:
    def __init__(self, existing: Iterable[str]) -> None:
        self._seen: set[str] = set()
        for name in existing:
            self._seen.add(name.casefold())

    def claim(self, stem: str) -> str:
        key = stem.casefold()
        if key not in self._seen:
            self._seen.add(key)
            return stem
        n = 2
        while True:
            suffix = f" ({n})"
            base = stem[: MAX_STEM - len(suffix)].rstrip(". ")
            candidate = base + suffix
            if candidate.casefold() not in self._seen:
                self._seen.add(candidate.casefold())
                return candidate
            n += 1


def note_stem(day: date, title: str) -> str:
    result = ""
    for ch in title:
        if ch in FORBIDDEN_NAME_CHARS:
            result += " "
        else:
            result += ch

    cleaned = ""
    for ch in result:
        if unicodedata.category(ch).startswith("C"):
            cleaned += " "
        else:
            cleaned += ch

    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    cleaned = cleaned.lstrip(". ").rstrip(". ")

    if not cleaned:
        cleaned = "untitled"

    stem = f"{day.isoformat()} · {cleaned}"

    if len(stem) > MAX_STEM:
        stem = stem[:MAX_STEM].rstrip(". ")

    return stem


def _one_line(text: str) -> str:
    return text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")


def _cell(text: str) -> str:
    text = _one_line(text)
    text = text.replace("|", "\\|")
    text = text.strip()
    return text if text else "—"


def _link_text(text: str) -> str:
    text = _one_line(text)
    text = text.replace("\\", "\\\\")
    text = text.replace("[", "\\[")
    text = text.replace("]", "\\]")
    return text


def _link_url(url: str) -> str:
    url = url.replace("<", "%3C").replace(">", "%3E")
    if "(" in url or ")" in url:
        url = f"<{url}>"
    return url


def _code(text: str) -> str:
    text = text.replace("`", "'")
    return f"`{text}`"


def _skill(name: str, profile: SkillsProfile) -> str:
    for skill in profile.skills:
        if skill.name == name and skill.note_link is not None:
            return f"[[{skill.note_link}]]"
    return name


def _count(n: int) -> str:
    return f"{n:,}".replace(",", " ")


def _duration(seconds: int) -> str:
    if seconds < 0:
        seconds = 0
    if seconds < 60:
        return f"{seconds} с"
    if seconds < 3600:
        mins = seconds // 60
        secs = seconds % 60
        return f"{mins} хв {secs} с"
    hours = seconds // 3600
    mins = (seconds % 3600) // 60
    return f"{hours} год {mins} хв"


def _skills_list(skills: tuple[str, ...], profile: SkillsProfile) -> str:
    if not skills:
        return "—"
    return ", ".join(_skill(s, profile) for s in skills)


def render_note(item: AgentItem, ctx: RunContext, names: NameRegistry) -> NoteDraft:
    stem = names.claim(note_stem(ctx.day, item.title))
    path = f"{ctx.task.output.folder}/{stem}.md"
    note_type = ctx.task.output.note_type
    title = item.title
    author = f"agent-runner/{ctx.task.id}"

    metadata: dict[str, Any] = {}
    metadata["status"] = ctx.task.output.status
    metadata["projects"] = list(ctx.task.output.projects)

    related: list[str] = []
    seen_related: set[str] = set()
    for s in item.skills_match:
        sk = _skill(s, ctx.profile)
        if sk.startswith("[[") and sk not in seen_related:
            seen_related.add(sk)
            related.append(sk)
    for s in item.skills_gap:
        sk = _skill(s, ctx.profile)
        if sk.startswith("[[") and sk not in seen_related:
            seen_related.add(sk)
            related.append(sk)
    metadata["related"] = related

    tags: list[str] = ["agent-feed", f"agent-task/{ctx.task.id}"]
    seen_tags: set[str] = set(tags)
    for t in ctx.task.output.tags:
        if t not in seen_tags:
            seen_tags.add(t)
            tags.append(t)
    for t in item.tags:
        if t not in seen_tags:
            seen_tags.add(t)
            tags.append(t)
    metadata["tags"] = tags

    if note_type in ("research", "knowledge"):
        seen_urls: set[str] = set()
        sources_list: list[str] = []
        for src in item.sources:
            if src.url not in seen_urls:
                seen_urls.add(src.url)
                sources_list.append(src.url)
        metadata["sources"] = sources_list

    lines: list[str] = []
    lines.append(f"# {item.title}")
    lines.append("")
    lines.append("## Коротко")
    lines.append(item.summary)
    lines.append("")
    lines.append("## Чому це для вас")
    lines.append(item.relevance)
    lines.append(f"Збіг навичок: {_skills_list(item.skills_match, ctx.profile)} · Прогалини: {_skills_list(item.skills_gap, ctx.profile)}")
    lines.append("")
    lines.append("## Факти")
    if item.facts:
        lines.append("| Поле | Значення |")
        lines.append("| --- | --- |")
        for key, value in item.facts.items():
            lines.append(f"| {_cell(key)} | {_cell(value)} |")
    else:
        lines.append("—")
    lines.append("")
    lines.append("## Джерела")
    for src in item.sources:
        link_text = _link_text(src.title)
        link_url = _link_url(src.url)
        if src.published_at is not None:
            lines.append(f"- [{link_text}]({link_url}) · {src.published_at}")
        else:
            lines.append(f"- [{link_text}]({link_url})")
    lines.append("")
    lines.append("## Походження")
    lines.append(f"Створено автоматично: завдання {_code(ctx.task.id)}, запуск {_code(ctx.run_id)}, модель {_code(ctx.model)}, {ctx.day.isoformat()}. Перевірте джерела перед використанням.")
    lines.append("")

    body = "\n".join(lines)

    return NoteDraft(
        path=path,
        note_type=note_type,
        title=title,
        author=author,
        metadata=metadata,
        body=body,
    )


def render_digest(
    ctx: RunContext, *, created: Sequence[str], rejected: Sequence[RejectedItem],
    archived: Sequence[ArchiveOutcome], run_notes: str, names: NameRegistry,
    unlinked_skills: Sequence[str] = (), stats: RunStats | None = None,
) -> NoteDraft:
    stem = names.claim(f"{ctx.day.isoformat()} {ctx.task.id}")
    path = f"{ctx.task.output.digest.folder}/{stem}.md"
    note_type = "daily"
    title = f"{ctx.task.title} · {ctx.day.isoformat()}"
    author = f"agent-runner/{ctx.task.id}"

    metadata: dict[str, Any] = {}
    metadata["status"] = "closed"
    metadata["projects"] = list(ctx.task.output.projects)
    metadata["related"] = [f"[[{s}]]" for s in created]
    metadata["tags"] = ["agent-feed", f"agent-task/{ctx.task.id}", "agent-digest"]

    lines: list[str] = []
    lines.append(f"# {title}")
    lines.append("")
    lines.append(f"Запуск {_code(ctx.run_id)}, модель {_code(ctx.model)}.")
    lines.append("")
    if stats is not None:
        lines.append(f"Ходи: {stats.turns} · пошуки: {stats.searches} · токени: вхід {_count(stats.tokens_in)}, вихід {_count(stats.tokens_out)} · час: {_duration(stats.duration_s)}")
        lines.append("")
    lines.append("## Нові нотатки")
    if created:
        for c in created:
            lines.append(f"- [[{c}]]")
    else:
        lines.append("—")
    lines.append("")
    lines.append("## Відхилено")
    if rejected:
        for r in rejected:
            title_clean = _one_line(r.title)
            lines.append(f"- {title_clean} — {REJECT_LABELS.get(r.reason, r.reason.value)}")
    else:
        lines.append("—")
    lines.append("")
    lines.append("## Архівування")
    if archived:
        for a in archived:
            file_stem = PurePosixPath(a.path).stem
            if a.archived:
                target_folder = str(PurePosixPath(a.target).parent)
                lines.append(f"- [[{file_stem}]] → {_code(target_folder)}")
            else:
                reason = a.blocked_reason or "без змін"
                lines.append(f"- [[{file_stem}]] залишилася на місці: {reason}")
    else:
        lines.append("—")
    lines.append("")
    if unlinked_skills:
        lines.append("## Профіль навичок")
        lines.append("Нотатки навичок не знайдено, навички записано без посилань:")
        for name in unlinked_skills:
            lines.append(f"- {_one_line(name)}")
        lines.append("")
    lines.append("## Примітки агента")
    if run_notes.strip():
        lines.append(run_notes)
    else:
        lines.append("—")
    lines.append("")

    body = "\n".join(lines)

    return NoteDraft(
        path=path,
        note_type=note_type,
        title=title,
        author=author,
        metadata=metadata,
        body=body,
    )
