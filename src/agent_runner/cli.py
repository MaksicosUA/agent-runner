"""Command line entry point. A3-0 registers the commands; their behaviour arrives in later A3 tasks."""

import argparse
from collections.abc import Callable, Sequence
from pathlib import Path
import sys

from . import __version__
from .errors import RunnerError
from .paths import RunnerPaths


Handler = Callable[[argparse.Namespace, RunnerPaths], int]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agent-runner", description="Run scheduled Agent Feeds tasks for the Knowledge Vault")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--config-dir", type=Path, help="Tasks, prompts and models.yaml (default ~/.config/pkams-agent-runner)")
    parser.add_argument("--state-dir", type=Path, help="Run journals, dedupe log and locks (default ~/.local/state/pkams-agent-runner)")
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("validate", help="Check task files, prompts and model profiles")

    run = commands.add_parser("run", help="Run one task now")
    run.add_argument("task", help="Task id")
    run.add_argument("--dry-run", action="store_true", help="Run the agent and render notes without writing to the Vault")
    run.add_argument("--vault-root", type=Path, help="Path to the Knowledge Vault")
    run.add_argument("--model", help="Model profile from models.yaml instead of the task's own")

    tick = commands.add_parser("tick", help="Run every enabled task whose latest schedule slot is still pending")
    tick.add_argument("--vault-root", type=Path, help="Path to the Knowledge Vault")

    status = commands.add_parser("status", help="Show tasks, next slots and recent runs")
    status.add_argument("task", nargs="?", help="Limit to one task id")

    serve = commands.add_parser("serve", help="Serve the local HTTP API for n8n")
    serve.add_argument("--listen", default="127.0.0.1:8765", metavar="HOST:PORT")
    serve.add_argument("--token-file", type=Path, help="API token file with mode 600")
    serve.add_argument("--max-wait", type=int, default=60, metavar="SEC")

    token = commands.add_parser("token", help="Manage the HTTP API token")
    token_commands = token.add_subparsers(dest="token_command", required=True)
    token_commands.add_parser("create", help="Create a new API token file")
    return parser


def _not_implemented(args: argparse.Namespace, paths: RunnerPaths) -> int:
    raise RunnerError(f"'{args.command}' is not implemented yet", code="not_implemented")


HANDLERS: dict[str, Handler] = {
    name: _not_implemented for name in ("validate", "run", "tick", "status", "serve", "token")
}


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        paths = RunnerPaths.resolve(config_dir=args.config_dir, state_dir=args.state_dir)
        return HANDLERS[args.command](args, paths)
    except RunnerError as error:
        print(f"agent-runner: {error.code}: {error.message}", file=sys.stderr)
        return error.exit_code
