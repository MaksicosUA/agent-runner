"""A3-4: VaultGateway over the real knowledge-service CLI, on a copy of the synthetic Vault.

Tests that need knowledge-service look for it next to this project (../knowledge-service with its .venv) or
at PKAMS_TEST_KS_ROOT. Process-level behaviour (environment, timeouts, bad output) uses a small fake CLI.
"""

from datetime import date
import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap
import unittest
from unittest.mock import patch

from agent_runner.domain import NoteDraft
from agent_runner.errors import VaultError
from agent_runner.vault_cli import KnowledgeServiceCLI

from tests.helpers import PROFILE_PATH, PROJECT_ROOT, make_sandbox


KS_ROOT = Path(os.environ.get("PKAMS_TEST_KS_ROOT", PROJECT_ROOT.parent / "knowledge-service"))
KS_PYTHON = KS_ROOT / ".venv" / "bin" / "python"
RADAR = "04_research/agent-feeds/tech-radar"
JOBS = "00_inbox/agent-feeds/jobs"
JOBS_ARCHIVE = "09_archive/agent-feeds/jobs"
OLD_JOB = f"{JOBS}/2026-11-01 · Synthetic Engineer at Example Corp.md"
OLD_RADAR = f"{RADAR}/2026-12-01 · Synthetic Agent Framework.md"


def draft(name: str, *, title: str | None = None, folder: str = RADAR, body: str | None = None) -> NoteDraft:
    title = title or name
    return NoteDraft(
        path=f"{folder}/{name}.md", note_type="research", title=title, author="agent-runner/tech-radar",
        metadata={
            "status": "planned", "tags": ["agent-feed", "agent-task/tech-radar"],
            "related": [], "projects": [], "sources": ["https://example.org/new"],
        },
        body=body if body is not None else f"# {title}\n\n## Коротко\nСинтетичний текст.\n",
    )


@unittest.skipUnless(KS_PYTHON.is_file(), f"knowledge-service venv not found at {KS_ROOT}")
class RealCliTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = make_sandbox(self)
        self.vault = KnowledgeServiceCLI(
            command=(str(KS_PYTHON), "-m", "knowledge_service"),
            vault_root=self.sandbox.vault_root,
            env={"PYTHONPATH": str(KS_ROOT / "src")},
            timeout_s=60,
        )

    def audit(self) -> dict:
        completed = subprocess.run(
            [*self.vault.command, f"--vault-root={self.sandbox.vault_root}", "--json", "audit", "--strict"],
            capture_output=True, env={"PYTHONPATH": str(KS_ROOT / "src"), "PYTHONDONTWRITEBYTECODE": "1"},
            timeout=60, check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout.decode() + completed.stderr.decode())
        return json.loads(completed.stdout)

    def files(self, folder: str) -> list[str]:
        return sorted(path.name for path in (self.sandbox.vault_root / folder).iterdir())

    # --- reads --------------------------------------------------------------------------------------

    def test_read_note_returns_the_body(self):
        body = self.vault.read_note(PROFILE_PATH)
        self.assertTrue(body.startswith("\n# Профіль навичок") or body.startswith("# Профіль навичок"), body[:40])
        self.assertIn("## Навички", body)
        self.assertNotIn("schema_version", body)

    def test_read_missing_note(self):
        with self.assertRaises(VaultError) as ctx:
            self.vault.read_note("05_knowledge/profile/Missing.md")
        self.assertEqual(ctx.exception.code, "not_found")

    def test_read_invalid_note(self):
        profile = self.sandbox.vault_root / "05_knowledge" / "profile"
        (profile / "Legacy.md").write_text("---\ntype: knowledge\n---\n# Legacy\n", encoding="utf-8")
        (profile / "Invalid.md").write_text(
            '---\nschema_version: "1.0"\ntype: knowledge\ntitle: [unclosed\n---\n# Invalid\n', encoding="utf-8")
        (profile / "Plain.md").write_text("# No YAML\n", encoding="utf-8")
        for name in ("Legacy", "Invalid", "Plain"):
            with self.subTest(name), self.assertRaises(VaultError) as ctx:
                self.vault.read_note(f"05_knowledge/profile/{name}.md")
            self.assertEqual(ctx.exception.code, "invalid_note")

    def test_existing_basenames(self):
        self.assertEqual(self.vault.existing_basenames(), frozenset({
            "Профіль навичок",
            "2026-12-01 · Synthetic Agent Framework",
            "2026-11-01 · Synthetic Engineer at Example Corp",
        }))

    def test_list_notes_with_states(self):
        self.assertEqual(self.vault.list_notes(), {
            PROFILE_PATH: "draft",
            OLD_RADAR: "registered",
            OLD_JOB: "registered",
        })

    def test_obsidian_prefix(self):
        self.assertEqual(self.vault.obsidian_prefix, ("KnowLedgeVault",))  # default: parent of the Vault
        explicit = KnowledgeServiceCLI(command=self.vault.command, vault_root=self.sandbox.vault_root,
                                       obsidian_root=self.sandbox.base)
        self.assertEqual(explicit.obsidian_prefix, ("Obsidian", "KnowLedgeVault"))

    def test_find_notes_by_tag_and_dates(self):
        notes = self.vault.find_notes(tag="agent-task/tech-radar")
        self.assertEqual([note.path for note in notes], [OLD_RADAR])
        note = notes[0]
        self.assertEqual((note.title, note.note_type, note.status), ("Synthetic Agent Framework", "research", "planned"))
        self.assertEqual(note.note_id, "0b5f3c1e-7a2d-4c8e-9f1a-2b3c4d5e6f70")
        self.assertEqual(len(note.revision), 64)
        self.assertFalse(note.archived)
        self.assertEqual(self.vault.find_notes(tag="agent-task/tech-radar", created_from=date(2026, 12, 2)), [])
        expired = self.vault.find_notes(tag="agent-task/jobs", created_to=date(2026, 11, 9))
        self.assertEqual([note.path for note in expired], [OLD_JOB])
        self.assertEqual(self.vault.find_notes(tag="agent-task/jobs", created_to=date(2026, 10, 31)), [])

    def test_find_notes_pages_through_results(self):
        # Written as files directly into the sandbox: 105 CLI writes would take a minute.
        for index in range(105):
            (self.sandbox.vault_root / RADAR / f"2026-12-10 · Bulk {index:03d}.md").write_text(
                f'---\nschema_version: "1.0"\nid: ""\ntype: research\ntitle: "Bulk {index:03d}"\nstatus: planned\n'
                'created: "2026-12-10"\nupdated: "2026-12-10"\nauthor: "agent-runner/tech-radar"\nprojects: []\n'
                'related: []\ntags:\n  - agent-feed\n  - agent-task/tech-radar\nsources: []\n---\n# Bulk\n',
                encoding="utf-8")
        notes = self.vault.find_notes(tag="agent-task/tech-radar")
        self.assertEqual(len(notes), 106)
        self.assertEqual(len({note.path for note in notes}), 106)

    # --- create -------------------------------------------------------------------------------------

    def test_create_note_publishes_a_registered_note(self):
        created = self.vault.create_note(draft("2026-12-10 · New Tool", title="New Tool"), scopes=[RADAR])
        self.assertEqual(created.path, f"{RADAR}/2026-12-10 · New Tool.md")
        self.assertRegex(created.note_id, r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
        self.assertEqual(len(created.revision), 64)
        self.assertEqual(self.vault.read_note(created.path), "# New Tool\n\n## Коротко\nСинтетичний текст.\n")
        found = self.vault.find_notes(tag="agent-task/tech-radar", created_from=date(2026, 12, 2))
        self.assertEqual([note.title for note in found], ["New Tool"])
        self.assertEqual(self.audit()["errors"], 0)

    def test_option_like_values_are_data(self):
        for index, title in enumerate(("--write", "-x", "--scope=00_inbox")):
            with self.subTest(title=title):
                created = self.vault.create_note(
                    draft(f"2026-12-10 · option {index}", title=title, body=f"# {title}\n"), scopes=[RADAR])
                completed = subprocess.run(
                    [*self.vault.command, f"--vault-root={self.sandbox.vault_root}", "--json", "get",
                     f"--path={created.path}"],
                    capture_output=True, env={"PYTHONPATH": str(KS_ROOT / "src")}, timeout=60, check=True,
                )
                self.assertEqual(json.loads(completed.stdout)["metadata"]["title"], title)

    def test_create_refuses_existing_file(self):
        self.vault.create_note(draft("2026-12-10 · Twice"), scopes=[RADAR])
        with self.assertRaises(VaultError) as ctx:
            self.vault.create_note(draft("2026-12-10 · Twice", body="# other\n"), scopes=[RADAR])
        self.assertEqual(ctx.exception.code, "already_exists")
        self.assertEqual(self.vault.read_note(f"{RADAR}/2026-12-10 · Twice.md"), "# 2026-12-10 · Twice\n\n## Коротко\nСинтетичний текст.\n")

    def test_create_outside_scope_is_refused_before_the_cli(self):
        cases = {
            "other folder": (draft("x", folder="04_research"), [RADAR]),
            "other task folder": (draft("x", folder=JOBS), [RADAR]),
            "scope without agent-feeds": (draft("x", folder="04_research"), ["04_research"]),
            "no scope": (draft("x"), []),
            "dot-dot": (draft("../../01_ideas/x"), [RADAR]),
            "absolute": (NoteDraft(path="/tmp/x.md", note_type="research", title="x", author="", metadata={}, body=""), [RADAR]),
        }
        for label, (note, scopes) in cases.items():
            with self.subTest(label), patch("agent_runner.vault_cli.subprocess.run") as run:
                with self.assertRaises(VaultError) as ctx:
                    self.vault.create_note(note, scopes=scopes)
                self.assertIn(ctx.exception.code, {"scope_denied", "invalid_scope", "invalid_path"})
                run.assert_not_called()

    def test_knowledge_service_still_enforces_its_scope(self):
        # The scope check is repeated by knowledge-service: a scope that the adapter accepts but the CLI
        # rejects (an archive folder is not an active scope) fails there.
        with self.assertRaises(VaultError) as ctx:
            self.vault.create_note(draft("x", folder=JOBS_ARCHIVE), scopes=[JOBS_ARCHIVE])
        self.assertIn(ctx.exception.code, {"invalid_scope", "scope_denied"})
        self.assertEqual(self.files(JOBS_ARCHIVE), [])

    def test_missing_folder_has_a_clear_code(self):
        folder = "04_research/agent-feeds/not-created"
        with self.assertRaises(VaultError) as ctx:
            self.vault.create_note(draft("x", folder=folder), scopes=[folder])
        self.assertEqual(ctx.exception.code, "folder_missing")

    def test_error_messages_do_not_echo_cli_text(self):
        self.vault.create_note(draft("2026-12-10 · private-marker"), scopes=[RADAR])
        with self.assertRaises(VaultError) as ctx:
            self.vault.create_note(draft("2026-12-10 · private-marker"), scopes=[RADAR])
        self.assertNotIn("private-marker", str(ctx.exception))
        self.assertNotIn("Destination", str(ctx.exception))

    # --- archive ------------------------------------------------------------------------------------

    def old_job_revision(self) -> str:
        (note,) = self.vault.find_notes(tag="agent-task/jobs")
        return note.revision

    def test_archive_moves_the_note(self):
        target = f"{JOBS_ARCHIVE}/2026-11-01 · Synthetic Engineer at Example Corp.md"
        outcome = self.vault.archive_note(OLD_JOB, expected_revision=self.old_job_revision(), target=target, scopes=[JOBS])
        self.assertTrue(outcome.archived)
        self.assertEqual(outcome.target, target)
        self.assertEqual(self.files(JOBS), [])
        self.assertEqual(self.files(JOBS_ARCHIVE), ["2026-11-01 · Synthetic Engineer at Example Corp.md"])
        (archived,) = self.vault.find_notes(tag="agent-task/jobs")
        self.assertTrue(archived.archived)
        self.assertEqual(self.vault.find_notes(tag="agent-task/jobs", include_archived=False), [])
        self.assertEqual(self.audit()["errors"], 0)

    def test_archive_dry_run_moves_nothing(self):
        target = f"{JOBS_ARCHIVE}/2026-11-01 · Synthetic Engineer at Example Corp.md"
        outcome = self.vault.archive_note(OLD_JOB, expected_revision=self.old_job_revision(), target=target,
                                          scopes=[JOBS], dry_run=True)
        self.assertFalse(outcome.archived)
        self.assertIsNone(outcome.blocked_reason)
        self.assertEqual(self.files(JOBS_ARCHIVE), [])

    def test_archive_with_stale_revision_fails(self):
        target = f"{JOBS_ARCHIVE}/2026-11-01 · Synthetic Engineer at Example Corp.md"
        with self.assertRaises(VaultError) as ctx:
            self.vault.archive_note(OLD_JOB, expected_revision="a" * 64, target=target, scopes=[JOBS])
        self.assertEqual(ctx.exception.code, "revision_conflict")
        self.assertEqual(self.files(JOBS_ARCHIVE), [])

    def test_archive_blocked_by_full_path_link_is_reported(self):
        revision = self.old_job_revision()
        (self.sandbox.vault_root / "01_ideas").mkdir()
        (self.sandbox.vault_root / "01_ideas" / "Mine.md").write_text(
            '---\nschema_version: "1.0"\nid: ""\ntype: idea\ntitle: "Mine"\nstatus: new\ncreated: "2026-12-01"\n'
            'updated: "2026-12-01"\nauthor: ""\nprojects: []\nrelated: []\ntags: []\n---\n'
            f"# Mine\n\n[[KnowLedgeVault/{OLD_JOB[:-3]}]]\n", encoding="utf-8")
        target = f"{JOBS_ARCHIVE}/2026-11-01 · Synthetic Engineer at Example Corp.md"
        outcome = self.vault.archive_note(OLD_JOB, expected_revision=revision, target=target, scopes=[JOBS])
        self.assertFalse(outcome.archived)
        self.assertEqual(outcome.blocked_reason, "move_link_conflict")
        self.assertEqual(self.files(JOBS), ["2026-11-01 · Synthetic Engineer at Example Corp.md"])

    def test_archive_target_outside_archive_root_is_refused(self):
        with patch("agent_runner.vault_cli.subprocess.run") as run:
            for target in (f"{RADAR}/x.md", "09_archive/x.md", f"{JOBS_ARCHIVE}/../x.md"):
                with self.subTest(target=target), self.assertRaises(VaultError):
                    self.vault.archive_note(OLD_JOB, expected_revision="a" * 64, target=target, scopes=[JOBS])
            run.assert_not_called()


FAKE_CLI = textwrap.dedent('''
    import json, os, sys, time
    mode = os.environ["FAKE_MODE"]
    record = os.environ.get("FAKE_RECORD")
    if record:
        with open(record, "w", encoding="utf-8") as out:
            json.dump({"argv": sys.argv[1:], "env": sorted(os.environ), "stdin": sys.stdin.read()}, out)
    if mode == "list":
        print(json.dumps([{"path": "a/B.md", "state": "registered"}]))
    elif mode == "create":
        print(json.dumps({"path": "p", "note_id": "i", "revision": "r"}))
    elif mode == "sleep":
        time.sleep(30)
    elif mode == "garbage":
        print("not json")
    elif mode == "error":
        sys.stderr.write(json.dumps({"error": "already_exists", "message": "private-marker"}))
        sys.exit(2)
    elif mode == "bad-code":
        sys.stderr.write(json.dumps({"error": "x; rm -rf /", "message": "m"}))
        sys.exit(2)
    elif mode == "commit-unknown":
        sys.exit(3)
''')


class ProcessTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = make_sandbox(self)
        self.script = self.sandbox.base / "fake_ks.py"
        self.script.write_text(FAKE_CLI, encoding="utf-8")
        self.record = self.sandbox.base / "record.json"

    def cli(self, mode: str, **kwargs) -> KnowledgeServiceCLI:
        return KnowledgeServiceCLI(
            command=(sys.executable, str(self.script)), vault_root=self.sandbox.vault_root,
            env={"FAKE_MODE": mode, "FAKE_RECORD": str(self.record)}, **kwargs,
        )

    def recorded(self) -> dict:
        return json.loads(self.record.read_text(encoding="utf-8"))

    def test_child_gets_a_minimal_environment(self):
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-secret", "PKAMS_TOKEN": "t"}):
            self.assertEqual(self.cli("list").existing_basenames(), frozenset({"B"}))
        env = set(self.recorded()["env"])
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertNotIn("PKAMS_TOKEN", env)
        self.assertNotIn("HOME", env)
        self.assertLessEqual(env, {"LANG", "LC_ALL", "PYTHONIOENCODING", "PYTHONDONTWRITEBYTECODE", "FAKE_MODE",
                                   "FAKE_RECORD", "LC_CTYPE", "PWD", "SHLVL", "_"})

    def test_body_goes_through_stdin_not_argv(self):
        body = "# Body\n\nprivate-body-marker\n"
        self.cli("create").create_note(draft("2026-12-10 · x", body=body), scopes=[RADAR])
        recorded = self.recorded()
        self.assertEqual(recorded["stdin"], body)
        self.assertFalse(any("private-body-marker" in arg for arg in recorded["argv"]))
        self.assertIn("--body-stdin", recorded["argv"])
        self.assertIn("--scoped-writer", recorded["argv"])
        self.assertIn(f"--scope={RADAR}", recorded["argv"])
        self.assertNotIn("--external-writers-stopped", recorded["argv"])
        self.assertTrue(all(arg.startswith("--") or arg in {"create"} for arg in recorded["argv"]))

    def test_read_timeout(self):
        with self.assertRaises(VaultError) as ctx:
            self.cli("sleep", timeout_s=0.5).existing_basenames()
        self.assertEqual(ctx.exception.code, "timeout")

    def test_write_timeout_is_commit_unknown(self):
        with self.assertRaises(VaultError) as ctx:
            self.cli("sleep", timeout_s=0.5).create_note(draft("x"), scopes=[RADAR])
        self.assertEqual(ctx.exception.code, "commit_unknown")

    def test_exit_3_is_commit_unknown(self):
        with self.assertRaises(VaultError) as ctx:
            self.cli("commit-unknown").create_note(draft("x"), scopes=[RADAR])
        self.assertEqual(ctx.exception.code, "commit_unknown")

    def test_invalid_output(self):
        with self.assertRaises(VaultError) as ctx:
            self.cli("garbage").existing_basenames()
        self.assertEqual(ctx.exception.code, "invalid_output")

    def test_error_code_is_kept_and_message_dropped(self):
        with self.assertRaises(VaultError) as ctx:
            self.cli("error").create_note(draft("x"), scopes=[RADAR])
        self.assertEqual(ctx.exception.code, "already_exists")
        self.assertNotIn("private-marker", str(ctx.exception))

    def test_unexpected_error_code_is_not_trusted(self):
        with self.assertRaises(VaultError) as ctx:
            self.cli("bad-code").create_note(draft("x"), scopes=[RADAR])
        self.assertEqual(ctx.exception.code, "invalid_output")

    def test_missing_executable(self):
        cli = KnowledgeServiceCLI(command=(str(self.sandbox.base / "missing"),), vault_root=self.sandbox.vault_root)
        with self.assertRaises(VaultError) as ctx:
            cli.existing_basenames()
        self.assertEqual(ctx.exception.code, "unavailable")

    def test_nul_in_values_is_refused(self):
        with patch("agent_runner.vault_cli.subprocess.run") as run:
            with self.assertRaises(VaultError) as ctx:
                self.cli("create").create_note(draft("x", title="a\x00b"), scopes=[RADAR])
            run.assert_not_called()
        self.assertEqual(ctx.exception.code, "invalid_input")

    def test_construction_rules(self):
        for kwargs in (
            {"command": ("knowledge-service",), "vault_root": self.sandbox.vault_root},
            {"command": (), "vault_root": self.sandbox.vault_root},
            {"command": (sys.executable,), "vault_root": Path("relative/vault")},
            {"command": (sys.executable,), "vault_root": self.sandbox.vault_root, "obsidian_root": Path("rel")},
            {"command": (sys.executable,), "vault_root": self.sandbox.vault_root, "obsidian_root": Path("/elsewhere")},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                KnowledgeServiceCLI(**kwargs)


if __name__ == "__main__":
    unittest.main()
