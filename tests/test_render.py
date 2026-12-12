import unittest
from datetime import date

from agent_runner.config import load_config
from agent_runner.domain import (
    AgentItem,
    ArchiveOutcome,
    NoteDraft,
    RejectedItem,
    RejectReason,
    SkillsProfile,
    Skill,
    Source,
)
from agent_runner.render import NameRegistry, REJECT_LABELS, RunContext, RunStats, note_stem, render_digest, render_note, _count, _duration
from tests.helpers import make_sandbox


PROFILE = SkillsProfile(
    skills=(
        Skill("Python", "senior", "05_knowledge/skills/Python"),
        Skill("RAG", "middle"),
        Skill("Kubernetes", "junior", "05_knowledge/skills/Kubernetes"),
    ),
    goals="",
    search_constraints="",
)

ITEM = AgentItem(
    title="LangGraph Platform 1.0",
    summary="Що це і що нового.",
    relevance="Чому це варто знати.",
    skills_match=("Python", "RAG"),
    skills_gap=("Kubernetes",),
    facts={"kind": "framework", "license": "MIT"},
    sources=(
        Source("https://example.org/post", "Release notes", "2026-12-05"),
        Source("https://example.com/a_(b)", "Docs [v1]", None),
    ),
    tags=("agents",),
)

EXPECTED_BODY = """\
# LangGraph Platform 1.0

## Коротко
Що це і що нового.

## Чому це для вас
Чому це варто знати.
Збіг навичок: [[05_knowledge/skills/Python]], RAG · Прогалини: [[05_knowledge/skills/Kubernetes]]

## Факти
| Поле | Значення |
| --- | --- |
| kind | framework |
| license | MIT |

## Джерела
- [Release notes](https://example.org/post) · 2026-12-05
- [Docs \\[v1\\]](<https://example.com/a_(b)>)

## Походження
Створено автоматично: завдання `tech-radar`, запуск `r-20261210-0900-tech-radar`, модель `qwen3`, 2026-12-10. Перевірте джерела перед використанням.
"""

EXPECTED_DIGEST_BODY = """\
# Радар технологій AI-інженерії · 2026-12-10

Запуск `r-20261210-0900-tech-radar`, модель `qwen3`.

## Нові нотатки
- [[2026-12-10 · LangGraph Platform 1.0]]
- [[2026-12-10 · Other]]

## Відхилено
- Fake tool — джерело не з результатів пошуку

## Архівування
- [[2026-11-01 · Old]] → `09_archive/agent-feeds/jobs`
- [[2026-11-02 · Linked]] залишилася на місці: move_link_conflict

## Примітки агента
Не знайдено першоджерела для двох пунктів.
"""


class RenderNoteTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = make_sandbox(self)
        self.config = load_config(self.sandbox.paths)
        self.task = self.config.tasks["tech-radar"]
        self.ctx = RunContext(
            task=self.task,
            run_id="r-20261210-0900-tech-radar",
            model="qwen3",
            day=date(2026, 12, 10),
            profile=PROFILE,
        )

    def test_basic_render(self):
        names = NameRegistry([])
        draft = render_note(ITEM, self.ctx, names)
        self.assertEqual(draft.path, "04_research/agent-feeds/tech-radar/2026-12-10 · LangGraph Platform 1.0.md")
        self.assertEqual(draft.note_type, "research")
        self.assertEqual(draft.title, "LangGraph Platform 1.0")
        self.assertEqual(draft.author, "agent-runner/tech-radar")
        self.assertEqual(list(draft.metadata), ["status", "projects", "related", "tags", "sources"])
        self.assertEqual(draft.metadata["status"], "planned")
        self.assertEqual(draft.metadata["projects"], [])
        self.assertEqual(draft.metadata["related"], ["[[05_knowledge/skills/Python]]", "[[05_knowledge/skills/Kubernetes]]"])
        self.assertEqual(draft.metadata["tags"], ["agent-feed", "agent-task/tech-radar", "ai-engineering", "learning", "agents"])
        self.assertEqual(draft.metadata["sources"], ["https://example.org/post", "https://example.com/a_(b)"])
        self.assertEqual(draft.body, EXPECTED_BODY)

    def test_jobs_task_no_sources(self):
        jobs_task = self.config.tasks["jobs"]
        jobs_ctx = RunContext(
            task=jobs_task,
            run_id="r-jobs",
            model="qwen3",
            day=date(2026, 12, 10),
            profile=PROFILE,
        )
        draft = render_note(ITEM, jobs_ctx, NameRegistry([]))
        self.assertTrue(draft.path.startswith("00_inbox/agent-feeds/jobs/"))
        self.assertNotIn("sources", draft.metadata)

    def test_empty_facts_and_skills(self):
        empty_item = AgentItem(
            title="Empty",
            summary="Sum",
            relevance="Rel",
            skills_match=(),
            skills_gap=(),
            facts={},
            sources=(),
            tags=(),
        )
        draft = render_note(empty_item, self.ctx, NameRegistry([]))
        self.assertIn("## Факти\n—\n", draft.body)
        self.assertIn("Збіг навичок: — · Прогалини: —", draft.body)

    def test_source_without_published_at(self):
        item_no_date = AgentItem(
            title="No date",
            summary="S",
            relevance="R",
            skills_match=(),
            skills_gap=(),
            facts={},
            sources=(Source("https://x.com", "T", None),),
            tags=(),
        )
        draft = render_note(item_no_date, self.ctx, NameRegistry([]))
        self.assertIn("- [T](https://x.com)\n", draft.body)
        self.assertNotIn(" · ", draft.body.split("## Джерела")[1].split("##")[0])

    def test_escapes(self):
        escape_item = AgentItem(
            title="Escapes",
            summary="S",
            relevance="R",
            skills_match=(),
            skills_gap=(),
            facts={"val": "a|b\nc"},
            sources=(
                Source("https://e.org/u", "x]](evil)", None),
                Source("https://e.org/<x>", "T", None),
            ),
            tags=(),
        )
        draft = render_note(escape_item, self.ctx, NameRegistry([]))
        self.assertIn("| a\\|b c |", draft.body)
        self.assertIn("[x\\]\\](evil)]", draft.body)
        self.assertIn("(https://e.org/%3Cx%3E)", draft.body)
        
        escape_ctx = RunContext(
            task=self.task,
            run_id="r",
            model="q`w",
            day=date(2026, 12, 10),
            profile=PROFILE,
        )
        draft2 = render_note(ITEM, escape_ctx, NameRegistry([]))
        self.assertIn("`q'w`", draft2.body)

    def test_carriage_returns_are_flattened(self):
        escape_item = AgentItem(
            title="Escapes",
            summary="S",
            relevance="R",
            skills_match=(),
            skills_gap=(),
            facts={"val": "a\r\nb\rc"},
            sources=(
                Source("https://e.org/u", "t\r1", None),
            ),
            tags=(),
        )
        draft = render_note(escape_item, self.ctx, NameRegistry([]))
        self.assertIn("| a b c |", draft.body)
        self.assertIn("[t 1]", draft.body)

        names = NameRegistry([])
        rejected = [RejectedItem("bad\r\ntitle", RejectReason.SCHEMA)]
        draft2 = render_digest(
            self.ctx,
            created=[],
            rejected=rejected,
            archived=[],
            run_notes="",
            names=names,
        )
        self.assertIn("- bad title — не пройшов перевірку формату", draft2.body)


class NoteStemTests(unittest.TestCase):
    def test_forbidden_chars(self):
        self.assertEqual(
            note_stem(date(2026, 12, 10), 'A/B: C? "D" [E] #F ^G |H <I> *J\\K'),
            "2026-12-10 · A B C D E F G H I J K",
        )

    def test_control_chars(self):
        self.assertEqual(
            note_stem(date(2026, 12, 10), "a\tb\u200bc\x00d"),
            "2026-12-10 · a b c d",
        )

    def test_hidden_leading_trailing(self):
        self.assertEqual(
            note_stem(date(2026, 12, 10), " ..hidden.. "),
            "2026-12-10 · hidden",
        )

    def test_untitled(self):
        self.assertEqual(
            note_stem(date(2026, 12, 10), "///"),
            "2026-12-10 · untitled",
        )

    def test_max_length(self):
        stem = note_stem(date(2026, 12, 10), "x" * 300)
        self.assertEqual(len(stem), 100)


class NameRegistryTests(unittest.TestCase):
    def test_case_insensitive(self):
        reg = NameRegistry(["2026-12-10 · A"])
        self.assertEqual(reg.claim("2026-12-10 · a"), "2026-12-10 · a (2)")

    def test_suffixes(self):
        reg = NameRegistry([])
        s = "2026-12-10 · Test"
        self.assertEqual(reg.claim(s), s)
        self.assertEqual(reg.claim(s), f"{s} (2)")
        self.assertEqual(reg.claim(s), f"{s} (3)")

    def test_truncation(self):
        reg = NameRegistry([])
        long_stem = "2026-12-10 · " + "x" * 87
        self.assertEqual(len(long_stem), 100)
        first = reg.claim(long_stem)
        second = reg.claim(long_stem)
        self.assertEqual(first, long_stem)
        self.assertEqual(len(second), 100)
        self.assertTrue(second.endswith(" (2)"))

    def test_different_paths(self):
        reg = NameRegistry([])
        config = load_config(make_sandbox(self).paths)
        ctx = RunContext(
            task=config.tasks["tech-radar"],
            run_id="r",
            model="m",
            day=date(2026, 12, 10),
            profile=PROFILE,
        )
        d1 = render_note(ITEM, ctx, reg)
        d2 = render_note(ITEM, ctx, reg)
        self.assertNotEqual(d1.path, d2.path)


class DigestTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = make_sandbox(self)
        self.config = load_config(self.sandbox.paths)
        self.task = self.config.tasks["tech-radar"]
        self.ctx = RunContext(
            task=self.task,
            run_id="r-20261210-0900-tech-radar",
            model="qwen3",
            day=date(2026, 12, 10),
            profile=PROFILE,
        )

    def test_full_digest(self):
        names = NameRegistry([])
        created = ["2026-12-10 · LangGraph Platform 1.0", "2026-12-10 · Other"]
        rejected = [RejectedItem("Fake tool", RejectReason.UNKNOWN_SOURCE, "secret-detail")]
        archived = [
            ArchiveOutcome("00_inbox/agent-feeds/jobs/2026-11-01 · Old.md", True, "09_archive/agent-feeds/jobs/2026-11-01 · Old.md"),
            ArchiveOutcome("00_inbox/agent-feeds/jobs/2026-11-02 · Linked.md", False, "09_archive/agent-feeds/jobs/2026-11-02 · Linked.md", "move_link_conflict"),
        ]
        draft = render_digest(
            self.ctx,
            created=created,
            rejected=rejected,
            archived=archived,
            run_notes="Не знайдено першоджерела для двох пунктів.",
            names=names,
        )
        self.assertEqual(draft.path, "08_daily/agent-feeds/2026-12-10 tech-radar.md")
        self.assertEqual(draft.note_type, "daily")
        self.assertEqual(draft.title, "Радар технологій AI-інженерії · 2026-12-10")
        self.assertEqual(draft.metadata["status"], "closed")
        self.assertEqual(draft.metadata["projects"], [])
        self.assertEqual(draft.metadata["related"], ["[[2026-12-10 · LangGraph Platform 1.0]]", "[[2026-12-10 · Other]]"])
        self.assertEqual(draft.metadata["tags"], ["agent-feed", "agent-task/tech-radar", "agent-digest"])
        self.assertEqual(draft.body, EXPECTED_DIGEST_BODY)
        self.assertNotIn("secret-detail", draft.body)

    def test_empty_digest(self):
        names = NameRegistry([])
        draft = render_digest(
            self.ctx,
            created=[],
            rejected=[],
            archived=[],
            run_notes="  ",
            names=names,
        )
        self.assertIn("## Нові нотатки\n—\n", draft.body)
        self.assertIn("## Відхилено\n—\n", draft.body)
        self.assertIn("## Архівування\n—\n", draft.body)
        self.assertIn("## Примітки агента\n—\n", draft.body)
        self.assertEqual(draft.metadata["related"], [])

    def test_unlinked_skills_are_named(self):
        draft = render_digest(self.ctx, created=[], rejected=[], archived=[], run_notes="", names=NameRegistry([]),
                              unlinked_skills=["Python", "Machine\nlearning"])
        self.assertIn(
            "## Профіль навичок\nНотатки навичок не знайдено, навички записано без посилань:\n"
            "- Python\n- Machine learning\n\n## Примітки агента", draft.body)

    def test_second_digest_suffix(self):
        names = NameRegistry([])
        render_digest(self.ctx, created=[], rejected=[], archived=[], run_notes="", names=names)
        draft2 = render_digest(self.ctx, created=[], rejected=[], archived=[], run_notes="", names=names)
        self.assertEqual(draft2.path, "08_daily/agent-feeds/2026-12-10 tech-radar (2).md")

    def test_digest_with_stats(self):
        names = NameRegistry([])
        created = ["2026-12-10 · LangGraph Platform 1.0", "2026-12-10 · Other"]
        rejected = [RejectedItem("Fake tool", RejectReason.UNKNOWN_SOURCE, "secret-detail")]
        archived = [
            ArchiveOutcome("00_inbox/agent-feeds/jobs/2026-11-01 · Old.md", True, "09_archive/agent-feeds/jobs/2026-11-01 · Old.md"),
            ArchiveOutcome("00_inbox/agent-feeds/jobs/2026-11-02 · Linked.md", False, "09_archive/agent-feeds/jobs/2026-11-02 · Linked.md", "move_link_conflict"),
        ]
        draft = render_digest(
            self.ctx,
            created=created,
            rejected=rejected,
            archived=archived,
            run_notes="Не знайдено першоджерела для двох пунктів.",
            names=names,
            stats=RunStats(turns=3, searches=10, tokens_in=24444, tokens_out=13784, duration_s=543),
        )
        expected_body = EXPECTED_DIGEST_BODY.replace(
            "Запуск `r-20261210-0900-tech-radar`, модель `qwen3`.\n\n",
            "Запуск `r-20261210-0900-tech-radar`, модель `qwen3`.\n\nХоди: 3 · пошуки: 10 · токени: вхід 24 444, вихід 13 784 · час: 9 хв 3 с\n\n",
        )
        self.assertEqual(draft.body, expected_body)

    def test_count_and_duration_format(self):
        self.assertEqual(_count(24444), "24 444")
        self.assertEqual(_count(999), "999")
        self.assertEqual(_count(1234567), "1 234 567")
        self.assertEqual(_duration(0), "0 с")
        self.assertEqual(_duration(45), "45 с")
        self.assertEqual(_duration(60), "1 хв 0 с")
        self.assertEqual(_duration(543), "9 хв 3 с")
        self.assertEqual(_duration(3725), "1 год 2 хв")
        self.assertEqual(_duration(-5), "0 с")

    def test_every_reject_reason_has_a_label(self):
        for reason in RejectReason:
            self.assertIn(reason, REJECT_LABELS)
            label = REJECT_LABELS[reason]
            self.assertIsInstance(label, str)
            self.assertTrue(len(label) > 0)
            self.assertNotEqual(label, reason.value)


class ImmutabilityTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = make_sandbox(self)
        self.config = load_config(self.sandbox.paths)
        self.task = self.config.tasks["tech-radar"]
        self.ctx = RunContext(
            task=self.task,
            run_id="r",
            model="m",
            day=date(2026, 12, 10),
            profile=PROFILE,
        )

    def test_render_note_does_not_mutate(self):
        item_copy = AgentItem(
            title="LangGraph Platform 1.0",
            summary="Що це і що нового.",
            relevance="Чому це варто знати.",
            skills_match=("Python", "RAG"),
            skills_gap=("Kubernetes",),
            facts={"kind": "framework", "license": "MIT"},
            sources=(
                Source("https://example.org/post", "Release notes", "2026-12-05"),
                Source("https://example.com/a_(b)", "Docs [v1]", None),
            ),
            tags=("agents",),
        )
        profile_copy = SkillsProfile(
            skills=(
                Skill("Python", "senior", "05_knowledge/skills/Python"),
                Skill("RAG", "middle"),
                Skill("Kubernetes", "junior", "05_knowledge/skills/Kubernetes"),
            ),
            goals="",
            search_constraints="",
        )
        render_note(item_copy, self.ctx, NameRegistry([]))
        self.assertEqual(item_copy, AgentItem(
            title="LangGraph Platform 1.0",
            summary="Що це і що нового.",
            relevance="Чому це варто знати.",
            skills_match=("Python", "RAG"),
            skills_gap=("Kubernetes",),
            facts={"kind": "framework", "license": "MIT"},
            sources=(
                Source("https://example.org/post", "Release notes", "2026-12-05"),
                Source("https://example.com/a_(b)", "Docs [v1]", None),
            ),
            tags=("agents",),
        ))
        self.assertEqual(profile_copy, SkillsProfile(
            skills=(
                Skill("Python", "senior", "05_knowledge/skills/Python"),
                Skill("RAG", "middle"),
                Skill("Kubernetes", "junior", "05_knowledge/skills/Kubernetes"),
            ),
            goals="",
            search_constraints="",
        ))


if __name__ == "__main__":
    unittest.main()
