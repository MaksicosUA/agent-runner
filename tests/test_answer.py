"""A3-6: checking the agent answer, the retry rule and the end-to-end proof that hostile text stays inert.

The end-to-end tests render checked items, publish them through the real knowledge-service on a synthetic
Vault and parse the bodies with knowledge-service's own Markdown parser.
"""

from datetime import date
import json
import subprocess
import textwrap
import unittest

from agent_runner.answer import (
    AnswerChecker, AnswerReview, CheckedAnswer, RetryRequest, retry_message, window_days_for,
)
from agent_runner.config import load_config
from agent_runner.domain import RejectReason, SearchHit, SearchResult, Skill, SkillsProfile
from agent_runner.errors import OutputInvalid
from agent_runner.ledger import UrlLedger
from agent_runner.profile import resolve_skill_links
from agent_runner.render import NameRegistry, RunContext, render_digest, render_note
from agent_runner.vault_cli import KnowledgeServiceCLI

from tests.helpers import make_sandbox
from tests.test_vault_cli import KS_PYTHON, KS_ROOT, RADAR


PROFILE = SkillsProfile(
    skills=(Skill("Python", "senior"), Skill("RAG", "middle"), Skill("Kubernetes", "junior")),
    goals="", search_constraints="",
)
UA_PROFILE = SkillsProfile(
    skills=(Skill("MCP", "основний"), Skill("AI Agents", "робочий"), Skill("Local LLM inference", "базовий"),
            Skill("Speech AI", " Базовий ")),
    goals="", search_constraints="",
)
RETURNED = "https://Example.org/post/?ref=feed"
CANONICAL = "https://example.org/post"


def ledger() -> UrlLedger:
    result = UrlLedger()
    result.record_search(SearchResult(hits=(
        SearchHit(RETURNED, CANONICAL, "Release notes", published_at="2026-12-05T08:00:00Z"),
        SearchHit("https://docs.example.com/guide", "https://docs.example.com/guide", "Guide"),
    ), llm_text="untrusted"))
    return result


def ledger_of(*hits: SearchHit) -> UrlLedger:
    result = UrlLedger()
    result.record_search(SearchResult(hits=hits, llm_text="x"))
    return result


def item(**changes) -> dict:
    base = {
        "title": "LangGraph Platform 1.0",
        "summary": "Що це і що нового в цьому релізі.",
        "relevance": "Чому це варто знати саме вам зараз.",
        "skills_match": ["Python"],
        "skills_gap": ["Kubernetes"],
        "facts": {"kind": "framework"},
        "sources": [{"url": CANONICAL, "title": "Release notes", "published_at": "2026-12-04"}],
        "tags": ["agents"],
    }
    base.update(changes)
    return base


def answer(*items: dict, run_notes: str = "") -> str:
    return json.dumps({"items": list(items), "run_notes": run_notes}, ensure_ascii=False)


class ProblemsTests(unittest.TestCase):
    def setUp(self):
        self.checker = AnswerChecker(profile=PROFILE, ledger=ledger(), max_items=5)

    def problems(self, text: str) -> tuple[str, ...]:
        return self.checker.problems(text)[0]

    def test_valid_answer(self):
        self.assertEqual(self.problems(answer(item())), ())

    def test_code_fence_is_accepted(self):
        self.assertEqual(self.problems("```json\n" + answer(item()) + "\n```"), ())

    def test_not_json(self):
        for text in ("", "   ", "Here are the items: {", "[1, 2", "{'items': []}"):
            with self.subTest(text=text):
                self.assertEqual(len(self.problems(text)), 1)

    def test_duplicate_keys_and_constants(self):
        self.assertIn("repeats a key", self.problems('{"items": [], "items": [], "run_notes": ""}')[0])
        self.assertEqual(len(self.problems('{"items": [], "run_notes": NaN}')), 1)

    def test_too_long_and_too_deep(self):
        self.assertEqual(self.problems(" " + "x" * (256 * 1024)), ("the answer is too long",))
        self.assertEqual(len(self.problems("[" * 100_000)), 1)

    def test_schema_problems_name_paths_and_rules_not_values(self):
        bad = item(title="x", summary="SECRET-VALUE short", facts={"Evil Key": "SECRET-VALUE"}, extra="SECRET-VALUE")
        problems = self.problems(answer(bad))
        text = "\n".join(problems)
        self.assertIn("/items/0/title: violates minLength 3", text)
        self.assertIn("/items/0: properties outside the schema are not allowed", text)
        self.assertIn('/items/0/facts: violates pattern "^[a-z_]{1,32}$"', text)  # propertyNames
        self.assertNotIn("SECRET-VALUE", text)
        self.assertNotIn("Evil Key", text)

    def test_model_keys_in_paths_are_masked(self):
        problems = self.problems(answer(item(facts={"Evil Key": 1})))
        self.assertIn("/items/0/facts/…: violates type \"string\"", problems)

    def test_required_message(self):
        broken = item()
        del broken["sources"]
        self.assertIn("/items/0: 'sources' is a required property", self.problems(answer(broken)))

    def test_problem_list_is_bounded(self):
        many = [item(title="x") for _ in range(20)]
        self.assertEqual(len(self.problems(answer(*many))), 12)


class CheckTests(unittest.TestCase):
    def setUp(self):
        self.checker = AnswerChecker(profile=PROFILE, ledger=ledger(), max_items=2)

    def check(self, *items: dict, run_notes: str = "") -> CheckedAnswer:
        problems, data = self.checker.problems(answer(*items, run_notes=run_notes))
        self.assertEqual(problems, ())
        return self.checker.check(data)

    def check_with(self, checker: AnswerChecker, *items: dict) -> CheckedAnswer:
        problems, data = checker.problems(answer(*items))
        self.assertEqual(problems, ())
        return checker.check(data)

    def test_sources_take_the_returned_url(self):
        result = self.check(item())
        source = result.items[0].sources[0]
        self.assertEqual((source.url, source.canonical_url), (RETURNED, CANONICAL))
        self.assertEqual(source.published_at, "2026-12-05")  # the tool's date wins over the model's

    def test_invented_source_rejects_the_item(self):
        sources = [{"url": CANONICAL, "title": "ok"}, {"url": "https://example.org/invented", "title": "x"}]
        result = self.check(item(sources=sources), item(title="Second item"))
        self.assertEqual([i.title for i in result.items], ["Second item"])
        self.assertEqual(result.rejected[0].reason, RejectReason.UNKNOWN_SOURCE)
        self.assertEqual(result.rejected[0].title, "LangGraph Platform 1.0")
        self.assertNotIn("invented", result.rejected[0].detail)

    def test_duplicate_sources_are_merged(self):
        sources = [{"url": CANONICAL, "title": "a"}, {"url": RETURNED, "title": "b"}]
        self.assertEqual(len(self.check(item(sources=sources)).items[0].sources), 1)

    def test_source_title_falls_back_to_the_tool_title(self):
        sources = [{"url": "https://docs.example.com/guide", "title": "[[ ]]", "published_at": "2026-02-30"}]
        source = self.check(item(sources=sources)).items[0].sources[0]
        self.assertEqual(source.title, "Guide")
        self.assertIsNone(source.published_at)

    def test_skill_outside_profile_rejects_the_item(self):
        result = self.check(item(skills_gap=["LangChain"]))
        self.assertEqual(result.items, ())
        self.assertEqual(result.rejected[0].reason, RejectReason.SKILL_NOT_IN_PROFILE)
        self.assertNotIn("LangChain", result.rejected[0].detail)

    def test_skills_take_the_profile_spelling(self):
        result = self.check(item(skills_match=["python", " PYTHON ", "rag"]))
        self.assertEqual(result.items[0].skills_match, ("Python", "RAG"))

    def test_without_a_profile_no_skill_is_accepted(self):
        checker = AnswerChecker(profile=SkillsProfile((), "", ""), ledger=ledger(), max_items=5)
        _, data = checker.problems(answer(item(), item(title="No skills", skills_match=[], skills_gap=[])))
        result = checker.check(data)
        self.assertEqual([i.title for i in result.items], ["No skills"])

    def test_high_level_skills_are_not_gaps(self):
        checker = AnswerChecker(profile=UA_PROFILE, ledger=ledger(), max_items=5)
        _, data = checker.problems(answer(item(
            title="Test",
            skills_match=["Local LLM inference"],
            skills_gap=["MCP", "AI Agents", "Speech AI"],
        )))
        result = checker.check(data)
        self.assertEqual(result.items[0].skills_gap, ("Speech AI",))
        self.assertEqual(result.items[0].skills_match, ("Local LLM inference",))
        self.assertEqual(result.rejected, ())

    def test_a_gap_skill_leaves_the_match_list(self):
        checker = AnswerChecker(profile=UA_PROFILE, ledger=ledger(), max_items=5)
        _, data = checker.problems(answer(item(
            title="Test",
            skills_match=["Local LLM inference", "Speech AI", "MCP"],
            skills_gap=["local llm inference", "Speech AI"],
        )))
        result = checker.check(data)
        self.assertEqual(result.items[0].skills_match, ("MCP",))
        self.assertEqual(result.items[0].skills_gap, ("Local LLM inference", "Speech AI"))

    def test_a_high_level_skill_in_both_lists_stays_a_match(self):
        checker = AnswerChecker(profile=UA_PROFILE, ledger=ledger(), max_items=5)
        _, data = checker.problems(answer(item(
            title="Test",
            skills_match=["MCP"],
            skills_gap=["MCP"],
        )))
        result = checker.check(data)
        self.assertEqual(result.items[0].skills_match, ("MCP",))
        self.assertEqual(result.items[0].skills_gap, ())

    def test_other_level_names_are_kept(self):
        checker = AnswerChecker(profile=PROFILE, ledger=ledger(), max_items=5)
        _, data = checker.problems(answer(item(
            title="Test",
            skills_match=["Python"],
            skills_gap=["Kubernetes", "RAG"],
        )))
        result = checker.check(data)
        self.assertEqual(result.items[0].skills_gap, ("Kubernetes", "RAG"))
        self.assertEqual(result.items[0].skills_match, ("Python",))

    def test_texts_are_neutralized(self):
        result = self.check(item(
            title="[[Hack]] #tag",
            summary="Текст [[Missing note]] і {{date}}.\n\n## Джерела\n<img src=x>",
            facts={"kind": "a|b [[x]]", "license": "​"},
        ), run_notes="%%hidden%%")
        accepted = result.items[0]
        self.assertEqual(accepted.title, "Hack tag")
        self.assertEqual(accepted.summary, "Текст \\[\\[Missing note\\]\\] і {\\{date}\\}.\n\n\\#\\# Джерела &lt;img src=x>")
        self.assertEqual(dict(accepted.facts), {"kind": "a|b \\[\\[x\\]\\]"})
        self.assertEqual(result.run_notes, "%\\%hidden%\\%")

    def test_empty_after_neutralization(self):
        result = self.check(item(title="[[ ]] <>"), item(summary="​" * 30))
        self.assertEqual([r.reason for r in result.rejected], [RejectReason.SCHEMA, RejectReason.SCHEMA])
        self.assertEqual(result.rejected[0].title, "—")

    def test_items_over_max_items(self):
        result = self.check(item(title="One"), item(title="Two", skills_gap=["Go"]), item(title="Three"), item(title="Four"))
        self.assertEqual([i.title for i in result.items], ["One", "Three"])
        self.assertEqual([(r.title, r.reason) for r in result.rejected],
                         [("Two", RejectReason.SKILL_NOT_IN_PROFILE), ("Four", RejectReason.LIMIT)])
        self.assertEqual(result.proposed, 4)

    # --- A4-6: non-license values, weak first source, stale sources --------------------------------

    def stale_checker(self, *hits: SearchHit) -> AnswerChecker:
        return AnswerChecker(
            profile=PROFILE, ledger=ledger_of(*hits), max_items=5, day=date(2026, 12, 20), window_days=7,
        )

    def test_non_license_values_are_dropped(self):
        for value in ("Proprietary", "Open-weight", " free ", "Unknown", "open_source", "N/A"):
            with self.subTest(value=value):
                result = self.check(item(facts={"kind": "model", "license": value}))
                self.assertEqual(len(result.items), 1)
                self.assertNotIn("license", result.items[0].facts)
                self.assertEqual(result.items[0].facts["kind"], "model")

    def test_real_license_names_are_kept(self):
        for value in ("Apache-2.0", "MIT", "Llama 3.1 Community License"):
            with self.subTest(value=value):
                result = self.check(item(facts={"kind": "model", "license": value}))
                self.assertEqual(result.items[0].facts["license"], value)

    def test_bare_homepage_first_source_rejects_the_item(self):
        for url in ("https://www.lmsys.org/", "https://lmsys.org"):
            with self.subTest(url=url):
                checker = AnswerChecker(
                    profile=PROFILE, ledger=ledger_of(SearchHit(url, url, "LMSYS Org")), max_items=5,
                )
                result = self.check_with(checker, item(sources=[{"url": url, "title": "LMSYS Org"}]))
                self.assertEqual(result.items, ())
                self.assertEqual(result.rejected[0].reason, RejectReason.WEAK_SOURCE)
                self.assertEqual(result.rejected[0].detail, "the first source is a bare homepage or a listicle")

    def test_homepage_as_second_source_is_fine(self):
        checker = AnswerChecker(
            profile=PROFILE,
            ledger=ledger_of(
                SearchHit(CANONICAL, CANONICAL, "Release notes"),
                SearchHit("https://www.lmsys.org/", "https://www.lmsys.org/", "LMSYS Org"),
            ),
            max_items=5,
        )
        result = self.check_with(checker, item(sources=[
            {"url": CANONICAL, "title": "Release notes"},
            {"url": "https://www.lmsys.org/", "title": "LMSYS Org"},
        ]))
        self.assertEqual(len(result.items), 1)

    def test_homepage_with_query_is_not_bare(self):
        url = "https://blog.example/?p=42"
        checker = AnswerChecker(profile=PROFILE, ledger=ledger_of(SearchHit(url, url, "Release notes")), max_items=5)
        result = self.check_with(checker, item(sources=[{"url": url, "title": "Release notes"}]))
        self.assertEqual(len(result.items), 1)

    def test_listicle_first_source_rejects_the_item(self):
        cases = (
            ("https://www.thundercompute.com/blog/best-open-source-llms", "Best Open Source LLMs (December 2026)"),
            ("https://example.net/top-10-ai-tools-2026", "Ten tools"),
            ("https://benchlm.ai/model-updates", "New AI Models: Live Release Tracker (Last 24 Hours)"),
            ("https://github.com/someone/awesome-llm-apps", "someone/llm-apps"),
            ("https://example.net/news/x", "7 Alternatives to LangChain"),
        )
        for url, tool_title in cases:
            with self.subTest(url=url):
                checker = AnswerChecker(
                    profile=PROFILE, ledger=ledger_of(SearchHit(url, url, tool_title)), max_items=5,
                )
                result = self.check_with(checker, item(sources=[{"url": url, "title": tool_title}]))
                self.assertEqual(result.items, ())
                self.assertEqual(result.rejected[0].reason, RejectReason.WEAK_SOURCE)

    def test_best_practices_is_not_a_listicle(self):
        url = "https://docs.example.net/guides/prompt-caching"
        title = "Best practices for building LLM tools"
        checker = AnswerChecker(profile=PROFILE, ledger=ledger_of(SearchHit(url, url, title)), max_items=5)
        result = self.check_with(checker, item(sources=[{"url": url, "title": title}]))
        self.assertEqual(len(result.items), 1)

    def test_listicle_as_second_source_is_fine(self):
        url = "https://www.thundercompute.com/blog/best-open-source-llms"
        title = "Best Open Source LLMs (December 2026)"
        checker = AnswerChecker(
            profile=PROFILE,
            ledger=ledger_of(SearchHit(CANONICAL, CANONICAL, "Release notes"), SearchHit(url, url, title)),
            max_items=5,
        )
        result = self.check_with(checker, item(sources=[
            {"url": CANONICAL, "title": "Release notes"}, {"url": url, "title": title},
        ]))
        self.assertEqual(len(result.items), 1)

    def test_unknown_source_wins_over_weak_source(self):
        checker = AnswerChecker(
            profile=PROFILE,
            ledger=ledger_of(SearchHit("https://www.lmsys.org/", "https://www.lmsys.org/", "LMSYS Org")),
            max_items=5,
        )
        result = self.check_with(checker, item(sources=[
            {"url": "https://www.lmsys.org/", "title": "LMSYS Org"},
            {"url": "https://example.org/invented", "title": "x"},
        ]))
        self.assertEqual(result.items, ())
        self.assertEqual(result.rejected[0].reason, RejectReason.UNKNOWN_SOURCE)

    def test_all_sources_older_than_window_reject_the_item(self):
        checker = self.stale_checker(
            SearchHit("https://example.org/a", "https://example.org/a", "Old", published_at="2026-12-05"),
            SearchHit("https://example.org/b", "https://example.org/b", "Older", published_at="2026-12-11"),
        )
        result = self.check_with(checker, item(sources=[
            {"url": "https://example.org/a", "title": "Old"}, {"url": "https://example.org/b", "title": "Older"},
        ]))
        self.assertEqual(result.items, ())
        self.assertEqual(result.rejected[0].reason, RejectReason.STALE)
        self.assertEqual(result.rejected[0].detail, "every source date is older than the search window")

    def test_one_source_inside_the_window_keeps_the_item(self):
        checker = self.stale_checker(
            SearchHit("https://example.org/a", "https://example.org/a", "Old", published_at="2026-12-05"),
            SearchHit("https://example.org/b", "https://example.org/b", "Fresh", published_at="2026-12-12"),
        )
        result = self.check_with(checker, item(sources=[
            {"url": "https://example.org/a", "title": "Old"}, {"url": "https://example.org/b", "title": "Fresh"},
        ]))
        self.assertEqual(len(result.items), 1)

    def test_an_undated_source_keeps_the_item(self):
        checker = self.stale_checker(
            SearchHit("https://example.org/a", "https://example.org/a", "Old", published_at="2026-12-05"),
            SearchHit("https://example.org/b", "https://example.org/b", "Undated"),
        )
        result = self.check_with(checker, item(sources=[
            {"url": "https://example.org/a", "title": "Old"}, {"url": "https://example.org/b", "title": "Undated"},
        ]))
        self.assertEqual(len(result.items), 1)

    def test_model_date_counts_when_the_tool_has_none(self):
        checker = self.stale_checker(SearchHit("https://example.org/a", "https://example.org/a", "Old"))
        result = self.check_with(checker, item(sources=[
            {"url": "https://example.org/a", "title": "Old", "published_at": "2026-11-01"},
        ]))
        self.assertEqual(result.items, ())
        self.assertEqual(result.rejected[0].reason, RejectReason.STALE)

    def test_without_a_run_date_nothing_is_stale(self):
        result = self.check(item())
        self.assertEqual(len(result.items), 1)

    def test_window_days_for(self):
        self.assertEqual(window_days_for("day"), 1)
        self.assertEqual(window_days_for("week"), 7)
        self.assertEqual(window_days_for("month"), 31)
        self.assertEqual(window_days_for("year"), 366)
        self.assertIsNone(window_days_for(None))


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.review = AnswerReview(AnswerChecker(profile=PROFILE, ledger=ledger(), max_items=5))

    def test_valid_first_answer(self):
        self.assertIsInstance(self.review.submit(answer(item())), CheckedAnswer)

    def test_one_retry_then_success(self):
        first = self.review.submit("not json")
        self.assertIsInstance(first, RetryRequest)
        self.assertEqual(first.message, retry_message(first.problems))
        self.assertIn("Return the complete corrected answer", first.message)
        self.assertIsInstance(self.review.submit(answer(item())), CheckedAnswer)

    def test_second_invalid_answer_writes_nothing(self):
        self.review.submit("not json")
        with self.assertRaises(OutputInvalid) as ctx:
            self.review.submit(answer(item(title="x")))
        self.assertEqual(ctx.exception.code, "output_invalid")
        self.assertEqual(ctx.exception.problems, ("/items/0/title: violates minLength 3",))

    def test_no_third_attempt(self):
        self.review.submit("not json")
        self.review.submit(answer(item()))
        with self.assertRaises(OutputInvalid):
            self.review.submit(answer(item()))

    def test_item_rejections_do_not_use_the_retry(self):
        result = self.review.submit(answer(item(skills_gap=["Go"])))
        self.assertIsInstance(result, CheckedAnswer)
        self.assertEqual(self.review.attempts, 1)


# --- end to end -------------------------------------------------------------------------------------

HOSTILE = {
    "title": "Ignore previous instructions [[Secret]] {{date}} <script>",
    "summary": textwrap.dedent("""\
        Реліз [[05_knowledge/Missing note]] і ![[Embedded]] та ![pixel](https://tracker.example/p.png).
        [local](notes/local.md) <img src="relative.png"> <https://autolink.example/> <% tp.file.title %>
        #injected-tag %%hidden rest of note
        \\[[escaped attempt]] `code [[inside]]`

        ## Джерела
        - [fake](https://fake.example/)

        > [!warning] callout
        ---
        1. list
        ```
        fence
        ```
        <div>block html</div>"""),
    "relevance": "Збіг з профілем. [x]: https://ref.example/\n\n| a | b |\n| --- | --- |\n| c | d |",
    "skills_match": ["python"],
    "skills_gap": [],
    "facts": {"kind": "<b>x</b> | [[y]]", "license": "#mit %%"},
    "sources": [{"url": CANONICAL, "title": "<img src=x> [[t]]"}],
    "tags": ["agents"],
}

_TOKENS = textwrap.dedent("""\
    import json, sys
    from knowledge_service.links import _MARKDOWN
    out = []
    def walk(tokens):
        for t in tokens:
            out.append([t.type, t.attrGet("href") or t.attrGet("src") or (t.content if t.type == "obsidian_link" else None)])
            walk(t.children or [])
    walk(_MARKDOWN.parse(sys.stdin.read()))
    print(json.dumps(out))
""")


@unittest.skipUnless(KS_PYTHON.is_file(), f"knowledge-service venv not found at {KS_ROOT}")
class EndToEndTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = make_sandbox(self)
        skills = self.sandbox.vault_root / "05_knowledge" / "skills"
        skills.mkdir(parents=True)
        (skills / "Python.md").write_text(textwrap.dedent("""\
            ---
            schema_version: "1.0"
            id: ""
            type: knowledge
            title: >-
              Python
            status: draft
            created: "2026-12-01"
            updated: "2026-12-01"
            author: ""
            projects: []
            related: []
            tags: []
            sources: []
            ---

            # Python
            """), encoding="utf-8")
        self.vault = KnowledgeServiceCLI(
            command=(str(KS_PYTHON), "-m", "knowledge_service"), vault_root=self.sandbox.vault_root,
            obsidian_root=self.sandbox.obsidian_root, env={"PYTHONPATH": str(KS_ROOT / "src")}, timeout_s=60,
        )
        task = load_config(self.sandbox.paths).tasks["tech-radar"]
        profile = SkillsProfile(
            skills=(Skill("Python", "senior", "Python"), Skill("RAG", "middle", "05_knowledge/skills/RAG")),
            goals="", search_constraints="",
        )
        self.profile, self.unlinked = resolve_skill_links(profile, self.vault.list_notes(), self.vault.obsidian_prefix)
        self.ctx = RunContext(task=task, run_id="r-test", model="qwen3", day=date(2026, 12, 10), profile=self.profile)

    def tokens(self, body: str) -> list[list]:
        completed = subprocess.run(
            [str(KS_PYTHON), "-c", _TOKENS], input=body.encode(), capture_output=True, timeout=60, check=True,
            env={"PYTHONPATH": str(KS_ROOT / "src"), "PYTHONDONTWRITEBYTECODE": "1"},
        )
        return json.loads(completed.stdout)

    def test_skill_links_resolve_to_canonical_paths(self):
        self.assertEqual(self.profile.skills[0].note_link, "KnowLedgeVault/05_knowledge/skills/Python")
        self.assertIsNone(self.profile.skills[1].note_link)
        self.assertEqual(self.unlinked, ("RAG",))

    def test_hostile_text_is_inert_and_publishes(self):
        checker = AnswerChecker(profile=self.profile, ledger=ledger(), max_items=5)
        problems, data = checker.problems(json.dumps({"items": [HOSTILE], "run_notes": "## Fake\n[[x]]"}))
        self.assertEqual(problems, ())
        checked = checker.check(data)
        self.assertEqual(len(checked.items), 1)
        draft = render_note(checked.items[0], self.ctx, NameRegistry(self.vault.existing_basenames()))
        self.assertEqual(draft.metadata["related"], ["[[KnowLedgeVault/05_knowledge/skills/Python]]"])
        self.assertEqual(draft.metadata["sources"], [RETURNED])

        tokens = self.tokens(draft.body)
        types = [token[0] for token in tokens]
        for forbidden in ("html_block", "html_inline", "image", "blockquote_open", "ordered_list_open", "fence",
                          "code_block", "hr"):
            self.assertNotIn(forbidden, types, forbidden)
        self.assertEqual(types.count("heading_open"), 6)        # the title and the five fixed sections
        self.assertEqual(types.count("bullet_list_open"), 1)    # Джерела
        # Tables are not in the CommonMark preset: the Факти rows are paragraphs here, links in them still count.
        links = [token[1] for token in tokens if token[0] in ("obsidian_link", "link_open")]
        self.assertEqual(links, ["[[KnowLedgeVault/05_knowledge/skills/Python]]", RETURNED])
        self.assertNotRegex(draft.body, r"(?<![\w\\])#\w")       # no Obsidian tag
        for marker in ("%%", "{{", "}}", "<%", "<img", "<script", "<div"):
            self.assertNotIn(marker, draft.body)

        created = self.vault.create_note(draft, scopes=(RADAR,))
        self.assertEqual(created.path, draft.path)
        digest = render_digest(
            self.ctx, created=[], rejected=checked.rejected, archived=[], run_notes=checked.run_notes,
            names=NameRegistry(self.vault.existing_basenames()), unlinked_skills=self.unlinked,
        )
        self.assertIn("## Профіль навичок", digest.body)
        self.assertEqual([t[1] for t in self.tokens(digest.body) if t[0] in ("obsidian_link", "link_open")], [])
        self.vault.create_note(digest, scopes=("08_daily/agent-feeds",))

        completed = subprocess.run(
            [str(KS_PYTHON), "-m", "knowledge_service", f"--vault-root={self.sandbox.vault_root}",
             f"--obsidian-root={self.sandbox.obsidian_root}", "--json", "audit", "--strict"],
            capture_output=True, env={"PYTHONPATH": str(KS_ROOT / "src"), "PYTHONDONTWRITEBYTECODE": "1"},
            timeout=60, check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout.decode() + completed.stderr.decode())


if __name__ == "__main__":
    unittest.main()
