"""Command line entry point: validate, run, idea, tick, status, report, serve and token.

`run`, `tick` and `status` print JSON on stdout (the shapes of docs/runner-api-contract.md); errors go to
stderr as `agent-runner: <code>: <message>`. Exit codes: 0 success, 1 a failed run or runtime error,
2 configuration or usage error.
"""

import argparse
import asyncio
from collections.abc import Callable, Sequence
from dataclasses import asdict
import json
import os
from pathlib import Path
import sys
from typing import Any

from . import __version__
from .capture import MAX_TEXT_CHARS, CaptureRequest
from .config import RunnerConfig, load_config
from .errors import ConfigError, InvalidRequest, ModelError, RunnerBusy, RunnerError, UnknownTask
from .journal import RunJournal, runner_lock
from .models import resolve_api_key
from .orchestrator import Orchestrator, RunRequest, SystemClock, seekrelay_tools
from .page_fetch import PageFetcher
from .paths import RunnerPaths
from .posting_check import RULES, SavedPosting, check_postings
from .prompts import list_prompt_variants, read_prompt
from .readiness import missing_services
from .report import build_report, parse_day
from .scheduler import DONE, NOT_READY, slot_state, task_status
from .server import create_token, serve
from .settings import RunnerSettings, load_settings
from .user_profile import load_user_profile
from .vault_cli import KnowledgeServiceCLI
from .workroute import WorkRouteDb


Handler = Callable[[argparse.Namespace, RunnerPaths], int]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agent-runner", description="Run scheduled Agent Feeds tasks for the Knowledge Vault")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--config-dir", type=Path, help="Tasks, prompts, models.yaml and runner.yaml (default ~/.config/pkams-agent-runner)")
    parser.add_argument("--state-dir", type=Path, help="Run journals, dedupe log and locks (default ~/.local/state/pkams-agent-runner)")
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("validate", help="Check task files, prompts, model profiles and runner.yaml")

    run = commands.add_parser("run", help="Run one task now")
    run.add_argument("task", help="Task id")
    run.add_argument("--dry-run", action="store_true", help="Run the agent and render notes without writing to the Vault")
    run.add_argument("--vault-root", type=Path, help="Path to the Knowledge Vault (default vault.root in runner.yaml)")
    run.add_argument("--model", help="Model profile from models.yaml instead of the task's own")
    run.add_argument("--prompt", metavar="NAME", help="Prompt variant <stem>.NAME.md instead of the task's main prompt (dry runs only)")
    run.add_argument("--detail", action="store_true", help="Print the full journal: queries, URLs, items, drafts")

    idea = commands.add_parser("idea", help="Turn a text file into idea notes with a capture task")
    idea.add_argument("task", help="Capture task id")
    idea.add_argument("--text-file", type=Path, required=True, help="UTF-8 file with the dictated or typed text")
    idea.add_argument("--typed", action="store_true", help="The text was typed, not dictated")
    idea.add_argument("--dry-run", action="store_true", help="Render the notes without writing to the Vault")
    idea.add_argument("--vault-root", type=Path, help="Path to the Knowledge Vault (default vault.root in runner.yaml)")
    idea.add_argument("--model", help="Model profile from models.yaml instead of the task's own")
    idea.add_argument("--prompt", metavar="NAME", help="Prompt variant <stem>.NAME.md (dry runs only)")
    idea.add_argument("--detail", action="store_true", help="Print the full journal with the drafts")

    tick = commands.add_parser("tick", help="Run every enabled task whose latest schedule slot is still pending")
    tick.add_argument("--vault-root", type=Path, help="Path to the Knowledge Vault (default vault.root in runner.yaml)")

    postings = commands.add_parser("check-postings", help="Open the links of saved jobs and print which are closed; writes nothing")
    postings.add_argument("--limit", type=int, default=100, help="At most this many cards, the newest first (default 100)")

    status = commands.add_parser("status", help="Show tasks, next slots and recent runs")
    status.add_argument("task", nargs="?", help="Limit to one task id")

    report = commands.add_parser(
        "report", help="Compare prompt variants over finished runs (dry runs only unless --write-runs)")
    report.add_argument("--task", help="Limit to one task id")
    report.add_argument("--since", metavar="YYYY-MM-DD", help="Count runs from this day on")
    report.add_argument("--until", metavar="YYYY-MM-DD", help="Count runs up to this day")
    report.add_argument("--write-runs", action="store_true", help="Count write runs as well as dry runs")

    serve = commands.add_parser("serve", help="Serve the local HTTP API for n8n")
    serve.add_argument("--listen", default="127.0.0.1:8765", metavar="HOST:PORT")
    serve.add_argument("--token-file", type=Path, help="API token file with mode 600 (default <config>/api-token)")
    serve.add_argument("--max-wait", type=int, default=60, metavar="SEC")
    serve.add_argument("--vault-root", type=Path, help="Path to the Knowledge Vault (default vault.root in runner.yaml)")

    token = commands.add_parser("token", help="Manage the HTTP API token")
    token_commands = token.add_subparsers(dest="token_command", required=True)
    create = token_commands.add_parser("create", help="Create a new API token file (<config>/api-token, mode 600)")
    create.add_argument("--force", action="store_true", help="Replace an existing token")
    return parser


# --- wiring -------------------------------------------------------------------------------------------


def make_orchestrator(paths: RunnerPaths, config: RunnerConfig, vault_root: Path | None) -> Orchestrator:
    """The real wiring; tests replace this function to inject fakes."""
    settings = load_settings(paths)
    vault = KnowledgeServiceCLI(
        command=settings.knowledge_service,
        vault_root=_vault_root(vault_root, settings),
        obsidian_root=settings.obsidian_root,
        timeout_s=settings.knowledge_service_timeout,
    )
    return Orchestrator(paths=paths, config=config, vault=vault, tools_factory=seekrelay_tools(settings.search),
                        workroute_db=settings.workroute_db, workroute_profile=settings.workroute_profile,
                        search_ready_url=settings.search.ready_url)


def _vault_root(explicit: Path | None, settings: RunnerSettings) -> Path:
    if explicit is not None:
        return Path(os.path.expanduser(explicit)).absolute()
    if settings.vault_root is None:
        raise ConfigError("no Vault root: pass --vault-root or set vault.root in runner.yaml")
    return settings.vault_root


# --- commands -----------------------------------------------------------------------------------------


def cmd_validate(args: argparse.Namespace, paths: RunnerPaths) -> int:
    config = load_config(paths)
    for task in (*config.tasks.values(), *config.captures.values()):
        read_prompt(task, paths)
        for variant in list_prompt_variants(task, paths):
            read_prompt(task, paths, variant)
    settings = load_settings(paths)
    settings.search.server()  # reads and checks the env file
    for label, program in (("knowledge_service.command[0]", Path(settings.knowledge_service[0])),
                           ("search_server.command", settings.search.command)):
        if not program.is_file() or not os.access(program, os.X_OK):
            raise ConfigError(f"runner.yaml: {label} is not an executable file")
    if any(task.context.profile_source == "workroute" for task in config.tasks.values()):
        if settings.workroute_profile is None:
            raise ConfigError("runner.yaml: context.profile_source workroute needs workroute.profile")
        load_user_profile(settings.workroute_profile)
    warnings = []
    for profile in config.models.values():
        try:
            resolve_api_key(profile)
        except ModelError as error:
            warnings.append(error.message)
    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)
    captures = f"{len(config.captures)} capture tasks, " if config.captures else ""
    print(f"ok: {len(config.tasks)} tasks, {captures}{len(config.models)} model profiles, runner.yaml")
    return 0


def cmd_run(args: argparse.Namespace, paths: RunnerPaths) -> int:
    if args.prompt is not None and not args.dry_run:
        print("error: --prompt needs --dry-run", file=sys.stderr)
        return 2
    config = load_config(paths)
    orchestrator = make_orchestrator(paths, config, args.vault_root)
    request = RunRequest(task=args.task, dry_run=args.dry_run, model=args.model, prompt=args.prompt)
    orchestrator.prepare(request)
    with runner_lock(paths):
        record = asyncio.run(orchestrator.execute(request))
    _print(record if args.detail else _public(record))
    return _report(record)


def cmd_idea(args: argparse.Namespace, paths: RunnerPaths) -> int:
    try:
        with open(args.text_file, "rb") as handle:
            data = handle.read(MAX_TEXT_CHARS * 4 + 1)
        text = data.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        raise InvalidRequest("--text-file must be a readable UTF-8 file of at most "
                             f"{MAX_TEXT_CHARS} characters") from None
    orchestrator = make_orchestrator(paths, load_config(paths), args.vault_root)
    request = CaptureRequest(
        task=args.task, text=text, source="text" if args.typed else "voice", received_at=orchestrator.clock.now(),
        dry_run=args.dry_run, model=args.model, prompt=args.prompt,
    )
    orchestrator.prepare(request)
    with runner_lock(paths):
        record = asyncio.run(orchestrator.execute(request))
    _print(record if args.detail else _public(record))
    return _report(record)


def cmd_tick(args: argparse.Namespace, paths: RunnerPaths) -> int:
    config = load_config(paths)
    orchestrator = make_orchestrator(paths, config, args.vault_root)
    started: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    failed = False
    try:
        with runner_lock(paths):
            orchestrator.housekeeping()
            for task in config.tasks.values():
                state = slot_state(task, orchestrator.journal.records(task.id), orchestrator.clock.now())
                if not state.due:
                    skipped.append({"task": task.id, "reason": state.skip})
                    continue
                [waiting] = missing_services([orchestrator.services(task)], orchestrator.probe)
                if waiting:
                    skipped.append({"task": task.id, "reason": NOT_READY, "waiting_for": waiting})
                    continue
                request = RunRequest(task=task.id, dry_run=False, reason=state.reason, slot=state.slot)
                record = asyncio.run(orchestrator.execute(request))
                started.append({"task": task.id, "run_id": record["run_id"], "reason": state.reason.value,
                                "status": record["status"], "error": record["error"]})
                failed |= _report(record) != 0
    except RunnerBusy:
        skipped = [{"task": task.id, "reason": "already_running"} for task in config.tasks.values()]
    _print({"started": started, "skipped": skipped})
    return 1 if failed else 0


def cmd_check_postings(args: argparse.Namespace, paths: RunnerPaths) -> int:
    """Stage 1 of the posting check as a trial: the database is only read, the result is only printed."""
    settings = load_settings(paths)
    if settings.workroute_db is None:
        raise ConfigError("check-postings needs workroute.db in runner.yaml")
    cards = [SavedPosting(card.id, card.title, card.company, card.url)
             for card in WorkRouteDb(settings.workroute_db).known_cards()[:max(0, args.limit)]]
    now = SystemClock().now()
    checks = check_postings(cards, fetch=PageFetcher().get, now=now)
    _print({"checked_at": now.isoformat(timespec="seconds"), "rules": RULES, "checks": [
        {"id": card.id, "title": card.title, "company": card.company,
         **{key: value for key, value in asdict(checks[card.id]).items() if key != "text"}} for card in cards]})
    return 0


def cmd_status(args: argparse.Namespace, paths: RunnerPaths) -> int:
    config = load_config(paths)
    if args.task is not None and args.task not in config.tasks:
        raise UnknownTask("no such task")
    journal = RunJournal(paths.runs_dir)
    now = SystemClock().now()
    tasks = [
        task_status(task, journal.records(task.id), now)
        for task in config.tasks.values() if args.task in (None, task.id)
    ]
    _print({"tasks": tasks})
    return 0


def cmd_report(args: argparse.Namespace, paths: RunnerPaths) -> int:
    """The report reads journals only: no configuration is loaded, so a broken task file does not matter."""
    since = parse_day(args.since, "since") if args.since is not None else None
    until = parse_day(args.until, "until") if args.until is not None else None
    if since is not None and until is not None and since > until:
        raise InvalidRequest("since must not be after until")
    _print(build_report(RunJournal(paths.runs_dir).records(), now=SystemClock().now(), task=args.task,
                        since=since, until=until, write_runs=args.write_runs))
    return 0


def cmd_serve(args: argparse.Namespace, paths: RunnerPaths) -> int:
    def factory(config: RunnerConfig) -> Orchestrator:
        return make_orchestrator(paths, config, args.vault_root)
    return serve(paths, listen=args.listen, token_file=args.token_file, max_wait=args.max_wait,
                 orchestrator_factory=factory)


def cmd_token(args: argparse.Namespace, paths: RunnerPaths) -> int:
    create_token(paths.token_file, force=args.force)
    print(f"created {paths.token_file}; copy the token from that file into the n8n credential")
    return 0


HANDLERS: dict[str, Handler] = {
    "validate": cmd_validate,
    "run": cmd_run,
    "idea": cmd_idea,
    "tick": cmd_tick,
    "check-postings": cmd_check_postings,
    "status": cmd_status,
    "report": cmd_report,
    "serve": cmd_serve,
    "token": cmd_token,
}


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        paths = RunnerPaths.resolve(config_dir=args.config_dir, state_dir=args.state_dir)
        return HANDLERS[args.command](args, paths)
    except RunnerError as error:
        print(f"agent-runner: {error.code}: {error.message}", file=sys.stderr)
        return error.exit_code


# --- output -------------------------------------------------------------------------------------------


def _public(record: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in record.items() if key != "detail"}


def _report(record: dict[str, Any]) -> int:
    if record["status"] in DONE:
        return 0
    message = (record.get("detail") or {}).get("error_message") or "the run did not finish"
    print(f"agent-runner: {record['run_id']}: {record['error']}: {message}", file=sys.stderr)
    return 1


def _print(document: dict[str, Any]) -> None:
    print(json.dumps(document, ensure_ascii=False, indent=2))
