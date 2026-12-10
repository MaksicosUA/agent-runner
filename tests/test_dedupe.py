import hashlib
import json
import shutil
import stat
import unittest
from datetime import date

from agent_runner.dedupe import DedupeEntry, DedupeLog, dedupe_items, item_keys, key_hash, normalize_text
from agent_runner.domain import AgentItem, RejectReason, Source
from agent_runner.errors import RunnerError
from tests.helpers import make_sandbox


def log_line(**changes) -> bytes:
    obj = {"day": "2026-12-10", "key": "a" * 64, "kind": "url", "run": "r", "task": "t", "v": 1}
    obj.update(changes)
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")


def item(
    title: str = "LangGraph Platform 1.0",
    urls: tuple[str, ...] = ("https://example.org/post",),
    facts: dict[str, str] | None = None,
) -> AgentItem:
    return AgentItem(
        title=title,
        summary="s" * 30,
        relevance="r" * 30,
        skills_match=(),
        skills_gap=(),
        facts=facts or {},
        sources=tuple(Source(url=u, title="t", canonical_url=u) for u in urls),
        tags=(),
    )


class NormalizeTextTests(unittest.TestCase):
    def test_normalize_text(self):
        self.assertEqual(normalize_text("LangGraph  Platform\\[1.0\\]"), "langgraph platform 1 0")
        self.assertEqual(normalize_text("  ÉCOLE_École "), "école école")
        self.assertEqual(normalize_text("[[ ]]"), "")


class ItemKeysTests(unittest.TestCase):
    def test_item_keys_basic(self):
        keys = item_keys(
            item(urls=("https://a.example/1", "https://b.example/2"), facts={"company_title": "Acme — AI Engineer"}),
            kinds=["url", "title", "fact:company_title"],
        )
        self.assertEqual(
            list(keys),
            [
                ("url", "url:https://a.example/1"),
                ("url", "url:https://b.example/2"),
                ("title", "title:langgraph platform 1 0"),
                ("fact:company_title", "fact:company_title:acme ai engineer"),
            ],
        )

    def test_item_keys_multiple_urls(self):
        keys = item_keys(
            item(urls=("https://a.example/1", "https://b.example/2")),
            kinds=["url"],
        )
        self.assertEqual(
            list(keys),
            [("url", "url:https://a.example/1"), ("url", "url:https://b.example/2")],
        )

    def test_item_keys_uses_url_when_canonical_none(self):
        src = Source(url="https://example.org/post", title="t", canonical_url=None)
        keys = item_keys(AgentItem(
            title="T", summary="s", relevance="r", skills_match=(), skills_gap=(),
            facts={}, sources=(src,), tags=(),
        ), kinds=["url"])
        self.assertEqual(list(keys), [("url", "url:https://example.org/post")])

    def test_item_keys_drops_duplicate_url(self):
        src1 = Source(url="https://example.org/post", title="t", canonical_url="https://example.org/post")
        src2 = Source(url="https://example.org/post", title="t", canonical_url="https://example.org/post")
        keys = item_keys(AgentItem(
            title="T", summary="s", relevance="r", skills_match=(), skills_gap=(),
            facts={}, sources=(src1, src2), tags=(),
        ), kinds=["url"])
        self.assertEqual(list(keys), [("url", "url:https://example.org/post")])

    def test_item_keys_no_fact_when_missing_or_empty(self):
        keys = item_keys(item(facts={}), kinds=["fact:company_title"])
        self.assertEqual(list(keys), [])
        keys = item_keys(item(facts={"company_title": "  "}), kinds=["fact:company_title"])
        self.assertEqual(list(keys), [])

    def test_item_keys_no_title_for_empty_normalized(self):
        keys = item_keys(item(title="[[ ]]"), kinds=["title"])
        self.assertEqual(list(keys), [])

    def test_item_keys_invalid_kind_raises(self):
        with self.assertRaises(ValueError):
            item_keys(item(), kinds=["author"])


class KeyHashTests(unittest.TestCase):
    def test_key_hash_properties(self):
        h = key_hash("url:https://example.org/post")
        self.assertEqual(len(h), 64)
        self.assertTrue(all(c in "0123456789abcdef" for c in h))
        self.assertEqual(h, hashlib.sha256(b"url:https://example.org/post").hexdigest())


class DedupeItemsTests(unittest.TestCase):
    def test_rejected_by_seen(self):
        h = key_hash("url:https://example.org/post")
        res = dedupe_items([item()], kinds=["url"], seen={h}, vault_titles=[], task_id="t", run_id="r", day=date.today())
        self.assertEqual(len(res.kept), 0)
        self.assertEqual(len(res.rejected), 1)
        self.assertEqual(res.rejected[0].reason, RejectReason.DUPLICATE)
        self.assertEqual(res.rejected[0].detail, "duplicate url key")
        self.assertNotIn("example.org", res.rejected[0].detail)

    def test_rejected_by_same_item_in_call(self):
        res = dedupe_items([item(), item()], kinds=["url"], seen=set(), vault_titles=[], task_id="t", run_id="r", day=date.today())
        self.assertEqual(len(res.kept), 1)
        self.assertEqual(len(res.rejected), 1)
        self.assertEqual(res.rejected[0].reason, RejectReason.DUPLICATE)

    def test_rejected_by_vault_title(self):
        res = dedupe_items([item()], kinds=["title"], seen=set(), vault_titles=["Langgraph platform 1.0"], task_id="t", run_id="r", day=date.today())
        self.assertEqual(len(res.kept), 0)
        self.assertEqual(len(res.rejected), 1)
        self.assertEqual(res.rejected[0].reason, RejectReason.DUPLICATE)

    def test_not_rejected_by_vault_title_when_kind_not_included(self):
        res = dedupe_items([item()], kinds=["url"], seen=set(), vault_titles=["Langgraph platform 1.0"], task_id="t", run_id="r", day=date.today())
        self.assertEqual(len(res.kept), 1)
        self.assertEqual(len(res.rejected), 0)

    def test_entries_structure(self):
        res = dedupe_items([item()], kinds=["url", "title"], seen=set(), vault_titles=[], task_id="tech-radar", run_id="run-1", day=date(2026, 12, 10))
        self.assertEqual(len(res.kept), 1)
        self.assertEqual(len(res.entries), 2)
        for e in res.entries:
            self.assertEqual(e.task, "tech-radar")
            self.assertEqual(e.day, date(2026, 12, 10))
            self.assertEqual(e.run_id, "run-1")

    def test_rejected_item_does_not_block_later_items(self):
        res = dedupe_items(
            [
                item(title="A", urls=("https://u1",)),
                item(title="B", urls=("https://u2", "https://u1")),
                item(title="C", urls=("https://u2",)),
            ],
            kinds=["url"],
            seen=set(),
            vault_titles=[],
            task_id="t",
            run_id="r",
            day=date.today(),
        )
        self.assertEqual([i.title for i in res.kept], ["A", "C"])
        self.assertEqual([i.title for i in res.rejected], ["B"])
        self.assertEqual(len(res.entries), 2)
        entry_urls = {e.key_hash for e in res.entries}
        self.assertIn(key_hash("url:https://u1"), entry_urls)
        self.assertIn(key_hash("url:https://u2"), entry_urls)

    def test_no_entries_for_rejected(self):
        res = dedupe_items([item(), item()], kinds=["url"], seen=set(), vault_titles=[], task_id="t", run_id="r", day=date.today())
        self.assertEqual(len(res.entries), 1)

    def test_item_with_no_keys_is_kept(self):
        no_src_item = AgentItem(
            title="T", summary="s", relevance="r", skills_match=(), skills_gap=(),
            facts={}, sources=(), tags=(),
        )
        res = dedupe_items([no_src_item], kinds=["url"], seen=set(), vault_titles=[], task_id="t", run_id="r", day=date.today())
        self.assertEqual(len(res.kept), 1)
        self.assertEqual(len(res.rejected), 0)


class DedupeLogTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = make_sandbox(self)
        self.log_path = self.sandbox.paths.dedupe_log

    def test_round_trip(self):
        entries1 = [DedupeEntry(task="tech-radar", day=date(2026, 12, 1), kind="url", key_hash=key_hash("url:https://a.com"), run_id="r1")]
        entries2 = [DedupeEntry(task="tech-radar", day=date(2026, 12, 10), kind="url", key_hash=key_hash("url:https://b.com"), run_id="r2")]
        entries3 = [DedupeEntry(task="jobs", day=date(2026, 6, 1), kind="url", key_hash=key_hash("url:https://c.com"), run_id="r3")]

        log = DedupeLog(self.log_path)
        log.append(entries1)
        log.append(entries2)
        log.append(entries3)

        log2 = DedupeLog(self.log_path)
        tech_keys = log2.load("tech-radar", since=date(2026, 12, 5))
        self.assertEqual(tech_keys, {key_hash("url:https://b.com")})
        jobs_keys = log2.load("jobs", since=date(2026, 1, 1))
        self.assertEqual(jobs_keys, {key_hash("url:https://c.com")})
        self.assertEqual(log2.skipped, 0)

    def test_missing_file(self):
        log = DedupeLog(self.log_path)
        self.assertEqual(log.load("t", since=date.today()), frozenset())
        self.assertEqual(log.skipped, 0)

    def test_invalid_lines_skipped(self):
        extra = json.loads(log_line())
        extra["extra"] = 1
        lines = [
            log_line(),
            b"not json",
            b"[1]",
            log_line(v=2),
            log_line(v=True),
            json.dumps(extra).encode("utf-8"),
            log_line(key="XYZ"),
            log_line(day="2026-13-01"),
            log_line(kind="author"),
            b"x" * 1025,
            b"\xff\xfe",
            b"",
        ]
        self.log_path.write_bytes(b"\n".join(lines) + b"\n")
        log = DedupeLog(self.log_path)
        self.assertEqual(log.load("t", since=date(2026, 1, 1)), frozenset({"a" * 64}))
        self.assertEqual(log.skipped, 10)

    def test_cut_last_line(self):
        self.log_path.write_bytes(log_line() + b"\n" + b'{"day":"2026-12-10","ke')
        log = DedupeLog(self.log_path)
        log.append([DedupeEntry(task="t", day=date(2026, 12, 10), kind="url", key_hash=key_hash("url:new"), run_id="r")])
        log2 = DedupeLog(self.log_path)
        self.assertEqual(log2.load("t", since=date(2026, 1, 1)), frozenset({"a" * 64, key_hash("url:new")}))
        self.assertEqual(log2.skipped, 1)

    def test_file_and_dir_modes(self):
        shutil.rmtree(self.sandbox.paths.state_dir)
        log = DedupeLog(self.log_path)
        log.append([DedupeEntry(task="t", day=date.today(), kind="url", key_hash=key_hash("url:x"), run_id="r")])
        self.assertTrue(self.log_path.exists())
        self.assertEqual(stat.S_IMODE(self.log_path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.log_path.parent.stat().st_mode), 0o700)

    def test_symlink_raises(self):
        target = self.sandbox.base / "target.txt"
        target.write_text("data")
        self.log_path.unlink(missing_ok=True)
        self.log_path.symlink_to(target)
        log = DedupeLog(self.log_path)
        with self.assertRaises(RunnerError) as ctx:
            log.load("t", since=date.today())
        self.assertEqual(ctx.exception.code, "dedupe_log_unavailable")
        self.assertNotIn(str(self.sandbox.base), str(ctx.exception))

        with self.assertRaises(RunnerError) as ctx:
            log.append([DedupeEntry(task="t", day=date.today(), kind="url", key_hash=key_hash("url:x"), run_id="r")])
        self.assertEqual(ctx.exception.code, "dedupe_log_unavailable")
        self.assertNotIn(str(self.sandbox.base), str(ctx.exception))
        self.assertEqual(target.read_text(), "data")
        self.assertTrue(target.exists())

    def test_append_empty_does_not_create(self):
        self.log_path.unlink(missing_ok=True)
        log = DedupeLog(self.log_path)
        log.append([])
        self.assertFalse(self.log_path.exists())

    def test_append_bad_key_hash_raises(self):
        self.log_path.unlink(missing_ok=True)
        log = DedupeLog(self.log_path)
        with self.assertRaises(ValueError):
            log.append([DedupeEntry(task="t", day=date.today(), kind="url", key_hash="x", run_id="r")])
        self.assertFalse(self.log_path.exists())

    def test_log_never_contains_key_text(self):
        res = dedupe_items(
            [item(title="Secret Title", urls=("https://example.org/secret-path",))],
            kinds=["url", "title"],
            seen=set(),
            vault_titles=[],
            task_id="t",
            run_id="r",
            day=date(2026, 12, 10),
        )
        self.assertEqual(len(res.entries), 2)
        log = DedupeLog(self.log_path)
        log.append(res.entries)
        data = self.log_path.read_bytes()
        self.assertNotIn(b"secret-path", data)
        self.assertNotIn(b"Secret", data)
        self.assertNotIn(b"secret title", data)
