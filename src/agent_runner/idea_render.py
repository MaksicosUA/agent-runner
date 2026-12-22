"""Pure Markdown rendering for one captured idea.

No file I/O, no clock, no Vault calls. The texts of an `Idea` were already checked and are safe Markdown, so
they are written as they are; only the raw source text of the user goes through `sanitize.clean_prose`.
"""

import re
from collections.abc import Sequence
from datetime import datetime
from pathlib import PurePosixPath
from typing import Any, Literal

from .domain import CaptureTask, Idea, IdeaProject, NoteDraft
from .render import NameRegistry, _code, note_stem
from .sanitize import clean_prose

MAX_SOURCE_CHARS = 25_000
MAX_SOURCE_PARAGRAPHS = 200
NOT_STATED = "Не уточнено."

# What the origin line says about the message the idea came from.
_SOURCE_KINDS: dict[str, str] = {"voice": "голосове повідомлення", "text": "текстове повідомлення"}

_WHITESPACE = re.compile(r"\s+")


def render_idea(
    idea: Idea, task: CaptureTask, names: NameRegistry, *,
    source_text: str, source: Literal["voice", "text"], received_at: datetime,
    run_id: str, model: str, obsidian_prefix: tuple[str, ...],
) -> NoteDraft:
    """One checked idea as a `NoteDraft` ready for `knowledge-service create --metadata`."""
    stem = names.claim(note_stem(received_at.date(), idea.title))

    metadata: dict[str, Any] = {}
    metadata["status"] = task.status
    metadata["priority"] = "medium"
    metadata["projects"] = [_project_link(project, obsidian_prefix) for project in idea.projects]
    metadata["related"] = []
    metadata["tags"] = _tags(task)

    lines: list[str] = [f"# {idea.title}", ""]
    _section(lines, "## Опис ідеї", _text(idea.summary))
    _section(lines, "## Проблема", _text(idea.problem))
    _section(lines, "## Запропоноване рішення", _text(idea.solution))
    _section(lines, "## Гіпотеза", _text(idea.hypothesis))
    _section(lines, "## Потенційна користь", _text(idea.benefit))
    _section(lines, "## Ризики та обмеження", _text(idea.risks))
    _section(lines, "## Наступні кроки", [f"- [ ] {_one_line(step)}" for step in idea.next_steps])
    _optional(lines, "## Варто уточнити", [f"- {_one_line(q)}" for q in idea.questions])
    _section(lines, "## Дослівний текст", _text(_source(source_text)))
    _optional(
        lines, "## Як зрозуміли розпізнані слова",
        [f"- «{c.heard}» → {c.meant}" for c in idea.corrections],
    )
    _section(lines, "## Походження", [_origin(task, run_id, model, source, received_at)])

    return NoteDraft(
        path=f"{task.folder}/{stem}.md",
        note_type=task.note_type,
        title=idea.title,
        author=f"agent-runner/{task.id}",
        metadata=metadata,
        body="\n".join(lines),
    )


# --- steps ------------------------------------------------------------------------------------------


def _section(lines: list[str], heading: str, body: Sequence[str]) -> None:
    """A heading, its lines and the blank line that closes the section."""
    lines.append(heading)
    lines.append("")
    lines.extend(body if body else [NOT_STATED])
    lines.append("")


def _optional(lines: list[str], heading: str, body: Sequence[str]) -> None:
    """A section that is left out completely when it has nothing to say."""
    if body:
        _section(lines, heading, body)


def _text(value: str | None) -> list[str]:
    """One already safe Markdown text; None and blanks become no line at all."""
    if value is None or not value.strip():
        return []
    return [value]


def _source(text: str) -> str:
    """The only raw input: the user's words, cleaned like any other untrusted prose."""
    return clean_prose(text, MAX_SOURCE_CHARS, max_paragraphs=MAX_SOURCE_PARAGRAPHS)


def _one_line(text: str) -> str:
    """A step or a question: every run of whitespace becomes one space."""
    return _WHITESPACE.sub(" ", text).strip()


def _project_link(project: IdeaProject, prefix: tuple[str, ...]) -> str:
    target = PurePosixPath(project.note).with_suffix("")
    return "[[" + "/".join([*prefix, str(target)]) + "]]"


def _tags(task: CaptureTask) -> list[str]:
    tags = ["agent-feed", f"agent-task/{task.id}"]
    seen = set(tags)
    for tag in task.tags:
        if tag not in seen:
            seen.add(tag)
            tags.append(tag)
    return tags


def _origin(task: CaptureTask, run_id: str, model: str, source: str, received_at: datetime) -> str:
    return (
        f"Створено автоматично: завдання {_code(task.id)}, запуск {_code(run_id)}, "
        f"модель {_code(model)}, {_SOURCE_KINDS[source]}, {received_at:%Y-%m-%d %H:%M}."
    )
