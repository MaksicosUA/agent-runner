"""Tests for `idea_render.render_idea`: one checked idea becomes one Vault note."""

from dataclasses import replace
from datetime import datetime
from pathlib import Path
import unittest

from agent_runner.domain import CaptureLimits, CaptureTask, Correction, Idea, IdeaProject
from agent_runner.idea_render import render_idea
from agent_runner.render import NameRegistry

RECEIVED_AT = datetime(2026, 3, 14, 9, 30)
RUN_ID = "r-1"
MODEL = "test-model"

GARDEN = IdeaProject(note="02_projects/Garden Helper/Garden Helper.md", name="Garden Helper")
SHELF = IdeaProject(note="02_projects/Book Shelf/Book Shelf.md", name="Book Shelf")

FULL = Idea(
    title="Полиця для рослин",
    summary="Дошка, на яку ставлять горщики.",
    problem="Горщики стоять на підлозі й заважають проходити.",
    solution="Прикрутити дошку до стіни на двох кронштейнах.",
    hypothesis="Якщо дошка вище за підвіконня, прохід залишається вільним.",
    benefit="Звільняється підлога біля стіни.",
    risks="Деревина може повестися від вологи.",
    next_steps=("Виміряти стіну", "Купити кронштейни"),
    projects=(GARDEN,),
    questions=("Яка довжина дошки?",),
    corrections=(Correction(heard="поличка", meant="полиця"),),
)

EXPECTED_BODY = """# Полиця для рослин

## Опис ідеї

Дошка, на яку ставлять горщики.

## Проблема

Горщики стоять на підлозі й заважають проходити.

## Запропоноване рішення

Прикрутити дошку до стіни на двох кронштейнах.

## Гіпотеза

Якщо дошка вище за підвіконня, прохід залишається вільним.

## Потенційна користь

Звільняється підлога біля стіни.

## Ризики та обмеження

Деревина може повестися від вологи.

## Наступні кроки

- [ ] Виміряти стіну
- [ ] Купити кронштейни

## Варто уточнити

- Яка довжина дошки?

## Дослівний текст

Записати ідею вголос.

## Як зрозуміли розпізнані слова

- «поличка» → полиця

## Походження

Створено автоматично: завдання `ideas`, запуск `r-1`, модель `test-model`, голосове повідомлення, 2026-03-14 09:30.
"""

EMPTY_SECTIONS = (
    "## Опис ідеї",
    "## Проблема",
    "## Запропоноване рішення",
    "## Гіпотеза",
    "## Потенційна користь",
    "## Ризики та обмеження",
    "## Наступні кроки",
)


def make_task(*, tags: tuple[str, ...] = ("capture",)) -> CaptureTask:
    return CaptureTask(
        id="ideas",
        title="Ідеї з голосу",
        enabled=True,
        timezone="Europe/Kyiv",
        model=MODEL,
        prompt="../prompts/voice.md",
        projects=(GARDEN, SHELF),
        limits=CaptureLimits(),
        note_type="idea",
        status="new",
        folder="01_ideas/agent-feeds/voice",
        tags=tags,
        source_path=Path("tasks/ideas.yaml"),
    )


def render(
    idea: Idea, *, source_text: str = "Записати ідею вголос.", source: str = "voice",
    prefix: tuple[str, ...] = ("Vault",), names: NameRegistry | None = None,
    task: CaptureTask | None = None,
):
    return render_idea(
        idea,
        task if task is not None else make_task(),
        names if names is not None else NameRegistry(()),
        source_text=source_text,
        source=source,
        received_at=RECEIVED_AT,
        run_id=RUN_ID,
        model=MODEL,
        obsidian_prefix=prefix,
    )


class RenderIdeaTests(unittest.TestCase):
    def test_full_idea_body(self):
        self.assertEqual(render(FULL).body, EXPECTED_BODY)

    def test_idea_with_only_a_title(self):
        body = render(Idea(title="Ідея без деталей")).body
        for heading in EMPTY_SECTIONS:
            self.assertIn(f"{heading}\n\nНе уточнено.\n\n", body)
        self.assertNotIn("## Варто уточнити", body)
        self.assertNotIn("## Як зрозуміли розпізнані слова", body)

    def test_metadata_is_exact_and_in_order(self):
        draft = render(FULL)
        self.assertEqual(
            draft.metadata,
            {
                "status": "new",
                "priority": "medium",
                "projects": ["[[Vault/02_projects/Garden Helper/Garden Helper]]"],
                "related": [],
                "tags": ["agent-feed", "agent-task/ideas", "capture"],
            },
        )
        self.assertEqual(list(draft.metadata), ["status", "priority", "projects", "related", "tags"])

    def test_metadata_lists_both_projects(self):
        draft = render(replace(FULL, projects=(GARDEN, SHELF)))
        self.assertEqual(
            draft.metadata["projects"],
            ["[[Vault/02_projects/Garden Helper/Garden Helper]]", "[[Vault/02_projects/Book Shelf/Book Shelf]]"],
        )

    def test_empty_prefix_has_no_leading_slash(self):
        draft = render(FULL, prefix=())
        self.assertEqual(draft.metadata["projects"], ["[[02_projects/Garden Helper/Garden Helper]]"])

    def test_task_tag_equal_to_agent_feed_is_not_repeated(self):
        draft = render(FULL, task=make_task(tags=("agent-feed", "capture", "agent-feed")))
        self.assertEqual(draft.metadata["tags"], ["agent-feed", "agent-task/ideas", "capture"])

    def test_taken_name_gets_a_number(self):
        names = NameRegistry(("2026-03-14 · Полиця для рослин",))
        draft = render(FULL, names=names)
        self.assertEqual(draft.path, "01_ideas/agent-feeds/voice/2026-03-14 · Полиця для рослин (2).md")

    def test_title_with_colon_and_slash_gives_a_safe_file_name(self):
        draft = render(Idea(title="Ідея: A/B"))
        self.assertEqual(draft.path, "01_ideas/agent-feeds/voice/2026-03-14 · Ідея A B.md")

    def test_source_text_is_inert_and_kept(self):
        draft = render(FULL, source_text="# x\n[[y]] <b>z</b>\n\nДругий абзац.")
        section = draft.body.split("## Дослівний текст\n\n", 1)[1]
        self.assertTrue(section.startswith("\\# x \\[\\[y\\]\\] &lt;b>z&lt;/b>\n\nДругий абзац.\n\n"))
        self.assertNotIn("[[y]]", section)
        self.assertNotIn("<b>", section)
        self.assertNotIn("…", section)

    def test_a_long_source_text_is_not_cut(self):
        text = "\n\n".join(f"Абзац {n}. " + "слово " * 30 for n in range(100))
        body = render(FULL, source_text=text).body
        self.assertEqual(body.count("\n\nАбзац "), 100)
        self.assertIn(" ".join(text.split("\n\n")[-1].split()), body)

    def test_escaped_idea_text_is_not_escaped_again(self):
        idea = Idea(title="Ідея", summary="Позначка \\# і посилання \\[тут\\].")
        self.assertIn("Позначка \\# і посилання \\[тут\\].", render(idea).body)

    def test_origin_line_for_voice(self):
        self.assertTrue(
            render(FULL, source="voice").body.endswith(
                "Створено автоматично: завдання `ideas`, запуск `r-1`, модель `test-model`, "
                "голосове повідомлення, 2026-03-14 09:30.\n"
            )
        )

    def test_origin_line_for_text(self):
        self.assertTrue(
            render(FULL, source="text").body.endswith(
                "Створено автоматично: завдання `ideas`, запуск `r-1`, модель `test-model`, "
                "текстове повідомлення, 2026-03-14 09:30.\n"
            )
        )

    def test_step_with_a_line_break_becomes_one_line(self):
        idea = Idea(title="Ідея", next_steps=("Виміряти\n\tстіну",))
        self.assertIn("- [ ] Виміряти стіну", render(idea).body)


if __name__ == "__main__":
    unittest.main()
