"""`agent-runner serve`: the local HTTP API for n8n (docs/runner-api-contract.md).

Standard library only: ThreadingHTTPServer answers requests, one worker thread runs the queue. One run at a
time for the whole runner: the worker holds the runner lock (journal.runner_lock) during each run, so the
server and CLI `run`/`tick` never overlap; a queued run waits while a CLI run holds the lock.

Request guards, in this order: `Host` must name the listen address (DNS rebinding, 421), any `Origin` is
refused (browsers, 403), every route except `GET /health` needs `Authorization: Bearer <token>` compared in
constant time (401). Bodies are at most 4 KiB of JSON (256 KiB for `PUT /tasks/{task}/prompts/{variant}`);
unknown fields are refused. Error messages are fixed texts that never repeat request data. Configuration is
read again for every request, so edits to task files and prompts apply without a restart.

`POST /ideas` hands a message of the user to a capture task. It always joins the queue instead of answering
`runner_busy`, and a message id that a run already took is answered with that run.
"""

import asyncio
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import stat
import sys
import threading
import time
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from . import __version__
from .capture import CaptureRequest, find_message_run
from .config import RunnerConfig, load_config
from .domain import CaptureTask, RunReason, RunStatus, Task, ToolName
from .employer_service import EmployerService, EmployerSetup
from .errors import (
    ConfigError, InvalidRequest, PromptConflict, PromptInvalid, RunnerBusy, RunnerError,
    TaskDisabled, UnknownModel, UnknownPrompt, UnknownTask,
)
from .journal import RUN_ID, RunJournal, runner_lock
from .models import make_model_client
from .orchestrator import Orchestrator, RunRequest, RunState, SystemClock
from .paths import RunnerPaths
from .posting_service import PostingService
from .prompts import (
    RESERVED_NAMES, PromptFile, is_variant_name, list_prompt_variants, prompt_file, prompt_files, write_variant,
)
from .readiness import missing_services
from .report import build_report, parse_day
from .scheduler import DONE, NOT_READY, SCHEDULED, slot_state, task_status
from .search_mcp import SeekRelayTools
from .settings import load_settings

MAX_BODY_BYTES = 4096
MAX_PROMPT_BODY_BYTES = 256 * 1024  # 32 KiB of text can grow up to 6 times as JSON escapes
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_TOKEN_FILE_BYTES = 1024
MAX_WAIT_LIMIT = 600
LOCK_POLL_SECONDS = 2.0
STOP_TIMEOUT_SECONDS = 30.0
TASK_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
MODEL_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
TOKEN = re.compile(r"^[A-Za-z0-9_-]{43,256}$")  # at least 32 random bytes in base64url
IDEA_FIELDS = frozenset({"task", "id", "text", "source", "received_at", "dry_run"})
MAX_IDEA_BODY_BYTES = 96 * 1024
MAX_WAITING_IDEAS = 20
MAX_IDEA_AGE = timedelta(days=60)  # well inside the 90 days a journal remembers a message id
RUN_FIELDS = frozenset({"task", "dry_run", "model", "reason", "if_older_than_h", "prompt"})
_PRIVATE_V4 = tuple(ipaddress.ip_network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))

OrchestratorFactory = Callable[[RunnerConfig], Orchestrator]


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra

    def payload(self) -> dict[str, Any]:
        return {"error": self.code, "message": self.message, **self.extra}


# --- start-up checks ----------------------------------------------------------------------------------


def parse_listen(value: str) -> tuple[str, int]:
    """HOST:PORT on loopback or a private IPv4 address (a Docker bridge gateway). Anything else is refused."""
    host, sep, port_text = value.rpartition(":")
    if not sep or not port_text.isascii() or not port_text.isdigit():
        raise ConfigError("--listen must be HOST:PORT")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        raise ConfigError("--listen needs an IP address, not a host name") from None
    port = int(port_text)
    if not 1 <= port <= 65535:
        raise ConfigError("--listen port must be 1-65535")
    allowed = address.is_loopback or (address.version == 4 and any(address in net for net in _PRIVATE_V4))
    if not allowed:
        raise ConfigError("--listen must be a loopback or private bridge address, never 0.0.0.0 or a public one")
    return str(address), port


def read_token(path: Path) -> bytes:
    """The API token. The file must be a regular file of the current user with mode 600, never a symlink."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except FileNotFoundError:
        raise ConfigError("token file not found; create it with 'agent-runner token create'") from None
    except OSError as exc:
        raise ConfigError(f"cannot open the token file ({type(exc).__name__})") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ConfigError("the token file is not a regular file")
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ConfigError("the token file must belong to the current user and have mode 600")
        data = os.read(fd, MAX_TOKEN_FILE_BYTES + 1)
    finally:
        os.close(fd)
    token = data.strip()
    if len(data) > MAX_TOKEN_FILE_BYTES or not TOKEN.match(token.decode("ascii", "replace")):
        raise ConfigError("the token file does not hold a valid token (at least 32 random bytes, base64url)")
    return token


def create_token(path: Path, *, force: bool = False) -> None:
    """Write a new token: 32 random bytes in base64url, mode 600. Refuses to replace one unless `force`."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32).encode("ascii") + b"\n"
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        os.write(fd, token)
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        if force:
            os.replace(temporary, path)
        else:
            os.link(temporary, path)  # fails if the file exists, unlike rename
    except FileExistsError:
        raise ConfigError("the token file already exists; use --force to replace it") from None
    finally:
        if temporary.exists():
            temporary.unlink()


# --- the run service ----------------------------------------------------------------------------------


@dataclass(eq=False)
class _Job:
    state: RunState
    orchestrator: Orchestrator
    cancel: threading.Event = field(default_factory=threading.Event)
    done: threading.Event = field(default_factory=threading.Event)
    running: bool = False
    loop: asyncio.AbstractEventLoop | None = None
    task: asyncio.Task | None = None

    @property
    def run_id(self) -> str:
        return self.state.run_id


class RunService:
    """The API without HTTP: validation, the queue, the worker, cancellation and long polling."""

    def __init__(
        self,
        *,
        paths: RunnerPaths,
        orchestrator_factory: OrchestratorFactory,
        config_loader: Callable[[RunnerPaths], RunnerConfig] = load_config,
        clock: Any = None,
    ) -> None:
        self.paths = paths
        self.journal = RunJournal(paths.runs_dir)
        self._factory = orchestrator_factory
        self._load = config_loader
        self._clock = clock or SystemClock()
        self._cond = threading.Condition()
        self._queue: deque[_Job] = deque()
        self._jobs: dict[str, _Job] = {}  # queued or running, in order
        self._stopping = False
        self._worker = threading.Thread(target=self._work, name="agent-runner-worker", daemon=True)

    # lifecycle

    def start(self) -> None:
        try:
            with runner_lock(self.paths):
                self.journal.close_unfinished(self._clock.now())
        except RunnerBusy:
            pass  # a CLI run is in progress; its own journal is live
        self._worker.start()

    def stop(self, timeout: float = STOP_TIMEOUT_SECONDS) -> None:
        with self._cond:
            self._stopping = True
            jobs = list(self._jobs.values())
            self._cond.notify_all()
        for job in jobs:
            self.cancel(job.run_id)
        if self._worker.is_alive():
            self._worker.join(timeout)

    # requests

    def tasks(self) -> dict[str, Any]:
        config = self._config()
        now = self._clock.now()
        return {"tasks": [{**task_status(task, self.journal.records(task.id), now),
                           "prompt_variants": list(self._variants(task))} for task in config.tasks.values()]}

    def submit(self, body: Any) -> tuple[int, dict[str, Any]]:
        fields = _run_fields(body)
        config = self._config()
        request = RunRequest(task=fields["task"], dry_run=fields["dry_run"], model=fields["model"],
                             reason=fields["reason"], prompt=fields["prompt"])
        task = config.tasks.get(request.task)
        if task is None:
            raise ApiError(404, "unknown_task", "no such task")
        if (request.model or task.model) not in config.models:
            raise ApiError(422, "unknown_model", "no such model profile in models.yaml")
        if request.prompt is not None and request.prompt not in self._variants(task):
            raise ApiError(422, "unknown_prompt", "no such prompt variant")
        if not task.enabled and not request.dry_run:
            raise ApiError(403, "task_disabled", "the task is disabled; only a dry run is allowed")
        hours = fields["if_older_than_h"]
        if hours is not None:
            recent = self._recent_scheduled_run(request.task, hours)
            if recent is not None:
                return 200, {"run_id": None, "status": "skipped", "reason": "recent_run", "last_run_id": recent}
        with self._cond:
            self._check_free(request.task)
            job = self._open(config, request)
        return 202, {"run_id": job.run_id, "status": RunStatus.QUEUED.value, "dry_run": request.dry_run}

    def submit_idea(self, body: Any) -> tuple[int, dict[str, Any]]:
        request = _idea_request(body, self._clock.now())
        config = self._config()
        task = config.captures.get(request.task)
        if task is None:
            raise ApiError(404, "unknown_task", "no such capture task")
        if not task.enabled and not request.dry_run:
            raise ApiError(403, "task_disabled", "the task is disabled; only a dry run is allowed")
        orchestrator = None
        if not request.dry_run:
            known = self._known_idea(task, request)
            if known is not None:
                return known
            orchestrator = self._factory(config)
            # Asked without the lock: a server that does not answer takes seconds.
            [waiting] = missing_services([orchestrator.services(task)], orchestrator.probe)
            if waiting:
                raise ApiError(409, NOT_READY, "the model server does not answer yet; send the message later",
                               waiting_for=waiting)
        with self._cond:
            if not request.dry_run:
                # Under the lock: the queued journal of a first request must be there before a repeat looks.
                known = self._known_idea(task, request)
                if known is not None:
                    return known
            if sum(isinstance(job.state.request, CaptureRequest) for job in self._jobs.values()) >= MAX_WAITING_IDEAS:
                raise ApiError(409, "runner_busy", "too many messages are waiting", run_id=None)
            job = self._open(config, request, orchestrator)
        return 202, {"run_id": job.run_id, "status": RunStatus.QUEUED.value, "dry_run": request.dry_run}

    def _known_idea(self, task: CaptureTask, request: CaptureRequest) -> tuple[int, dict[str, Any]] | None:
        known = find_message_run(self.journal.records(task.id), request.message_id)
        if known is None:
            return None
        return 200, {"run_id": known["run_id"], "status": known["status"], "dry_run": False}

    def tick(self) -> dict[str, Any]:
        config = self._config()
        now = self._clock.now()
        started: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        with self._cond:
            due = [task for task in config.tasks.values()
                   if slot_state(task, self.journal.records(task.id), now).due]
        # Asked without the lock: a service that does not answer takes seconds. The state is read again below.
        orchestrators = {task.id: self._factory(config) for task in due}
        waiting: dict[str, list[str]] = {}
        if due:
            services = [orchestrators[task.id].services(task) for task in due]
            missing = missing_services(services, orchestrators[due[0].id].probe)
            waiting = {task.id: names for task, names in zip(due, missing) if names}
        for task_id, names in waiting.items():
            print(f"agent-runner serve: {task_id} waits for {', '.join(names)}", file=sys.stderr)
        with self._cond:
            active = {job.state.task.id for job in self._jobs.values()}
            for task in config.tasks.values():
                if task.enabled and task.id in active:
                    skipped.append({"task": task.id, "reason": "already_running"})
                    continue
                state = slot_state(task, self.journal.records(task.id), now)
                if not state.due:
                    skipped.append({"task": task.id, "reason": state.skip})
                    continue
                if task.id in waiting:
                    skipped.append({"task": task.id, "reason": NOT_READY, "waiting_for": waiting[task.id]})
                    continue
                job = self._open(config, RunRequest(task=task.id, dry_run=False, reason=state.reason, slot=state.slot),
                                 orchestrators.get(task.id))
                started.append({"task": task.id, "run_id": job.run_id, "reason": state.reason.value})
        return {"started": started, "skipped": skipped}

    def get(self, run_id: str, *, wait: float = 0, detail: bool = False) -> dict[str, Any]:
        with self._cond:
            job = self._jobs.get(run_id)
        if job is not None and wait > 0:
            job.done.wait(wait)
        record = self.journal.read(run_id) if RUN_ID.match(run_id) else None
        if record is None:
            raise ApiError(404, "unknown_run", "no such run")
        return _fit(record) if detail else _public(record)

    def runs(self, *, task: str | None, limit: int) -> dict[str, Any]:
        return {"runs": [_public(record) for record in self.journal.records(task)[:limit]]}

    def report(self, *, task: str | None, since: date | None, until: date | None,
               write_runs: bool) -> dict[str, Any]:
        return build_report(self.journal.records(), now=self._clock.now(), task=task, since=since,
                            until=until, write_runs=write_runs)

    def cancel(self, run_id: str) -> dict[str, Any]:
        with self._cond:
            job = self._jobs.get(run_id)
            if job is not None:
                job.cancel.set()
                if job in self._queue:
                    self._queue.remove(job)
                    job.orchestrator.cancel_queued(job.state)
                    self._release(job)
                elif job.loop is not None and job.task is not None:
                    try:
                        job.loop.call_soon_threadsafe(job.task.cancel)
                    except RuntimeError:
                        pass  # the loop has just finished
        return self.get(run_id)

    # prompts

    def _task(self, task_id: str) -> Task:
        """The task of a prompt route. A disabled task is allowed: editing a prompt is not a run."""
        if not TASK_ID.match(task_id):
            raise ApiError(400, "invalid_request", "task must be a task id")
        task = self._config().tasks.get(task_id)
        if task is None:
            raise ApiError(404, "unknown_task", "no such task")
        return task

    def prompts(self, task_id: str) -> dict[str, Any]:
        task = self._task(task_id)
        with _prompt_errors():
            files = prompt_files(task, self.paths)
        return {"task": task_id, "prompts": [_prompt_entry(file) for file in files]}

    def prompt(self, task_id: str, name: str) -> dict[str, Any]:
        task = self._task(task_id)
        if name != "main" and not is_variant_name(name):
            raise ApiError(400, "invalid_request", "invalid prompt name")
        variant = None if name == "main" else name
        with _prompt_errors():
            file = prompt_file(task, self.paths, variant)
        return {"task": task_id, "prompt": _prompt_entry(file)}

    def save_prompt(self, task_id: str, name: str, body: Any) -> tuple[int, dict[str, Any]]:
        task = self._task(task_id)
        if name in RESERVED_NAMES:
            raise ApiError(403, "prompt_read_only", "the main prompt cannot be changed through the API")
        if not is_variant_name(name):
            raise ApiError(400, "invalid_request", "invalid prompt name")
        fields = _prompt_fields(body)
        with _prompt_errors():
            stored, created = write_variant(task, self.paths, name, fields["text"],
                                            base_sha256=fields["base_sha256"], now=self._clock.now())
        changed = created or fields["base_sha256"] != stored.sha256
        if changed:
            print(f"agent-runner serve: prompt variant saved: {task_id}/{name} {stored.sha256[:12]}",
                  file=sys.stderr)
        return (201 if created else 200,
                {"task": task_id, "prompt": _prompt_entry(stored), "created": created, "changed": changed})

    # internals

    def _variants(self, task: Task) -> tuple[str, ...]:
        """The task's prompt variants; a listing that fails for any reason is an empty one."""
        try:
            return list_prompt_variants(task, self.paths)
        except RunnerError:
            return ()

    def _config(self) -> RunnerConfig:
        try:
            return self._load(self.paths)
        except ConfigError as error:
            print(f"agent-runner serve: {error.code}: {error.message}", file=sys.stderr)
            raise ApiError(500, "config_invalid", "the runner configuration is invalid; see the server log") from None

    def _check_free(self, task_id: str) -> None:
        for job in self._jobs.values():
            if job.state.task.id == task_id:
                raise ApiError(409, "task_busy", "this task is already queued or running", run_id=job.run_id)
        if self._jobs:
            raise ApiError(409, "runner_busy", "another run is in progress", run_id=next(iter(self._jobs)))
        try:
            with runner_lock(self.paths):
                pass
        except RunnerBusy:
            raise ApiError(409, "runner_busy", "a command line run is in progress", run_id=None) from None

    def _open(self, config: RunnerConfig, request: RunRequest | CaptureRequest,
              orchestrator: Orchestrator | None = None) -> _Job:
        orchestrator = orchestrator or self._factory(config)
        try:
            state = orchestrator.open_run(request)
        except UnknownPrompt as error:  # the variant file went away after submit() checked it
            raise ApiError(422, error.code, error.message) from None
        except (UnknownTask, UnknownModel, TaskDisabled, InvalidRequest) as error:
            raise ApiError(400, error.code, error.message) from None
        job = _Job(state=state, orchestrator=orchestrator)
        self._jobs[job.run_id] = job
        self._queue.append(job)
        self._cond.notify_all()
        return job

    def _recent_scheduled_run(self, task_id: str, hours: int) -> str | None:
        since = self._clock.now() - timedelta(hours=hours)
        for record in self.journal.records(task_id):
            finished = _datetime(record.get("finished_at"))
            if (record.get("reason") in SCHEDULED and record.get("status") in DONE
                    and finished is not None and finished >= since):
                return record["run_id"]
        return None

    def _release(self, job: _Job) -> None:
        """Forget a finished job; call with the condition held."""
        self._jobs.pop(job.run_id, None)
        job.running = False
        job.done.set()
        self._cond.notify_all()

    def _work(self) -> None:
        while True:
            with self._cond:
                while not self._queue and not self._stopping:
                    self._cond.wait()
                if not self._queue:
                    return
                job = self._queue.popleft()
            self._run_when_free(job)

    def _run_when_free(self, job: _Job) -> None:
        try:
            while True:
                if job.cancel.is_set() or self._stopping:
                    job.orchestrator.cancel_queued(job.state)
                    return
                try:
                    lock = runner_lock(self.paths)
                    lock.__enter__()
                except RunnerBusy:
                    time.sleep(LOCK_POLL_SECONDS)  # a CLI run holds the lock; stay queued
                    continue
                try:
                    with self._cond:
                        job.running = True
                        keep = set(self._jobs)
                    job.orchestrator.housekeeping(keep=keep)
                    asyncio.run(self._execute(job))
                finally:
                    lock.__exit__(None, None, None)
                return
        except asyncio.CancelledError:
            return  # run_opened journaled the cancellation
        except BaseException as error:  # the worker must survive; the journal must not stay `running`
            print(f"agent-runner serve: run {job.run_id} failed: {type(error).__name__}", file=sys.stderr)
            if job.state.status in (RunStatus.QUEUED, RunStatus.RUNNING):
                code = error.code if isinstance(error, RunnerError) else "internal_error"
                job.state.fail(code, f"unexpected {type(error).__name__}")
                try:
                    job.orchestrator.journal.write(job.state.record())
                except RunnerError:
                    pass
        finally:
            with self._cond:
                self._release(job)

    async def _execute(self, job: _Job) -> None:
        job.loop = asyncio.get_running_loop()
        job.task = asyncio.current_task()
        if job.cancel.is_set():
            job.orchestrator.cancel_queued(job.state)
            return
        await job.orchestrator.run_opened(job.state, should_stop=job.cancel.is_set)


# --- HTTP ---------------------------------------------------------------------------------------------


class _Handler(BaseHTTPRequestHandler):
    server_version = "agent-runner"
    sys_version = ""
    timeout = 30  # seconds to send a request; long polling waits are not affected
    service: RunService
    token: bytes
    expected_host: str
    max_wait: int

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PUT(self) -> None:
        self._dispatch("PUT")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def do_PATCH(self) -> None:
        self._dispatch("PATCH")

    def do_HEAD(self) -> None:
        self._dispatch("HEAD")

    def do_OPTIONS(self) -> None:
        self._dispatch("OPTIONS")

    def _dispatch(self, method: str) -> None:
        try:
            status, payload = self._route(method)
        except ApiError as error:
            status, payload = error.status, error.payload()
        except Exception as error:
            print(f"agent-runner serve: internal error: {type(error).__name__}", file=sys.stderr)
            status, payload = 500, {"error": "internal_error", "message": "internal error; see the server log"}
        self._send(status, payload)

    def _route(self, method: str) -> tuple[int, dict[str, Any]]:
        hosts = self.headers.get_all("Host") or []
        if len(hosts) != 1 or hosts[0].strip().lower() != self.expected_host:
            raise ApiError(421, "misdirected_request", "the Host header does not match the server address")
        if self.headers.get_all("Origin"):
            raise ApiError(403, "forbidden_origin", "browser requests are not accepted")
        url = urlsplit(self.path)
        path = url.path
        query = _query(url.query)

        if path == "/health":
            _allow(method, "GET")
            _no_query(query)
            return 200, {"status": "ok", "version": __version__}
        self._authorize()

        if path == "/tasks":
            _allow(method, "GET")
            _no_query(query)
            return 200, self.service.tasks()
        if path == "/tick":
            _allow(method, "POST")
            _no_query(query)
            self._body(allow_empty=True)
            return 202, self.service.tick()
        if path == "/ideas":
            _allow(method, "POST")
            _no_query(query)
            return self.service.submit_idea(self._body(allow_empty=False, limit=MAX_IDEA_BODY_BYTES))
        if path == "/runs":
            if method == "POST":
                _no_query(query)
                return self.service.submit(self._body(allow_empty=False))
            _allow(method, "GET")
            _only(query, {"task", "limit"})
            task = query.get("task")
            if task is not None and not TASK_ID.match(task):
                raise ApiError(400, "invalid_request", "task must be a task id")
            limit = _int(query.get("limit"), "limit", 1, 50, default=20)
            return 200, self.service.runs(task=task, limit=limit)
        if path == "/report":
            _allow(method, "GET")
            _only(query, {"task", "since", "until", "write_runs"})
            try:
                return 200, self.service.report(**_report_query(query))
            except InvalidRequest as error:
                raise ApiError(400, "invalid_request", error.message) from None
        parts = path.split("/")
        if len(parts) == 4 and parts[1] == "tasks" and parts[3] == "prompts":
            _allow(method, "GET")
            _no_query(query)
            return 200, self.service.prompts(parts[2])
        if len(parts) == 5 and parts[1] == "tasks" and parts[3] == "prompts":
            _no_query(query)
            if method == "PUT":
                return self.service.save_prompt(parts[2], parts[4],
                                                self._body(allow_empty=False, limit=MAX_PROMPT_BODY_BYTES))
            _allow(method, "GET")
            return 200, self.service.prompt(parts[2], parts[4])
        if len(parts) == 3 and parts[1] == "runs":
            _allow(method, "GET")
            _only(query, {"wait", "detail"})
            wait = _int(query.get("wait"), "wait", 0, self.max_wait, default=0)
            detail = query.get("detail")
            if detail not in (None, "full"):
                raise ApiError(400, "invalid_request", "detail must be 'full'")
            return 200, self.service.get(parts[2], wait=wait, detail=detail == "full")
        if len(parts) == 4 and parts[1] == "runs" and parts[3] == "cancel":
            _allow(method, "POST")
            _no_query(query)
            self._body(allow_empty=True)
            return 202, self.service.cancel(parts[2])
        raise ApiError(404, "not_found", "no such resource")

    def _authorize(self) -> None:
        values = self.headers.get_all("Authorization") or []
        scheme, _, given = (values[0] if len(values) == 1 else "").partition(" ")
        if scheme != "Bearer" or not hmac.compare_digest(given.strip().encode("utf-8", "replace"), self.token):
            raise ApiError(401, "unauthorized", "missing or wrong token")

    def _body(self, *, allow_empty: bool, limit: int = MAX_BODY_BYTES) -> Any:
        if self.headers.get("Transfer-Encoding"):
            raise ApiError(400, "invalid_request", "chunked bodies are not accepted")
        length_text = self.headers.get("Content-Length", "0").strip()
        if not length_text.isascii() or not length_text.isdigit():
            raise ApiError(400, "invalid_request", "invalid Content-Length")
        length = int(length_text)
        if length > limit:
            self.close_connection = True
            raise ApiError(400, "invalid_request", f"the body is larger than {limit // 1024} KiB")
        data = self.rfile.read(length) if length else b""
        if not data.strip():
            if allow_empty:
                return None
            raise ApiError(400, "invalid_request", "a JSON body is required")
        content_type = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if content_type != "application/json":
            raise ApiError(400, "invalid_request", "Content-Type must be application/json")
        try:
            body = json.loads(data.decode("utf-8"), object_pairs_hook=_no_duplicates, parse_constant=_no_constant)
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise ApiError(400, "invalid_request", "the body is not valid UTF-8 JSON") from None
        if allow_empty and body != {}:
            raise ApiError(400, "invalid_request", "this request takes no body")
        return None if allow_empty else body

    def _send(self, status: int, payload: Mapping[str, Any]) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def log_message(self, format: str, *args: Any) -> None:
        line = (format % args).translate({code: "?" for code in range(32)})[:300]
        sys.stderr.write(f"agent-runner serve: {line}\n")

    def log_request(self, code: Any = "-", size: Any = "-") -> None:
        path = urlsplit(getattr(self, "path", "") or "").path[:120]
        self.log_message("%s %s %s", getattr(self, "command", "-"), path, code)


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_server(
    service: RunService, *, host: str, port: int, token: bytes, max_wait: int,
) -> ThreadingHTTPServer:
    handler = type("Handler", (_Handler,), {"service": service, "token": token, "max_wait": max_wait})
    server_class = type("Server", (_Server,), {"address_family": socket.AF_INET6 if ":" in host else socket.AF_INET})
    server = server_class((host, port), handler)
    bound = server.server_address[1]  # port 0 (tests) binds a free port
    handler.expected_host = f"[{host}]:{bound}" if ":" in host else f"{host}:{bound}"
    return server


def serve(
    paths: RunnerPaths, *, listen: str, token_file: Path | None, max_wait: int,
    orchestrator_factory: OrchestratorFactory,
) -> int:
    host, port = parse_listen(listen)
    if not 1 <= max_wait <= MAX_WAIT_LIMIT:
        raise ConfigError(f"--max-wait must be 1-{MAX_WAIT_LIMIT}")
    token = read_token(token_file or paths.token_file)
    load_config(paths)  # refuse to start on a broken configuration
    service = RunService(paths=paths, orchestrator_factory=orchestrator_factory)
    server = make_server(service, host=host, port=port, token=token, max_wait=max_wait)
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown, daemon=True).start())
    postings = PostingService(lambda: _postings_database(paths))
    service.start()
    postings.start()
    employers = EmployerService(paths, lambda: _employer_setup(paths))
    employers.start()
    print(f"agent-runner serve: listening on {host}:{port}", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        employers.stop()
        postings.stop()
        service.stop()
    return 0


def _postings_database(paths: RunnerPaths) -> Path | None:
    """Where the posting check works, or None while `workroute.check_postings` is off."""
    settings = load_settings(paths)
    return settings.workroute_db if settings.check_postings else None


def _employer_setup(paths: RunnerPaths) -> EmployerSetup | None:
    """What the employer check needs, or None while `workroute.employer_model` is not set."""
    settings = load_settings(paths)
    if settings.employer_model is None or settings.workroute_db is None:
        return None
    profile = load_config(paths).models.get(settings.employer_model)
    if profile is None:
        raise ConfigError("runner.yaml: workroute.employer_model is not a profile of models.yaml")
    services = {"search": settings.search.ready_url, "model": profile.ready_url}
    return EmployerSetup(
        database=settings.workroute_db,
        model=lambda: make_model_client(profile),
        tools=lambda: SeekRelayTools.connect(settings.search.server(), allowed={ToolName.WEB_SEARCH}),
        services={name: url for name, url in services.items() if url is not None},
    )


# --- helpers ------------------------------------------------------------------------------------------


def _run_fields(body: Any) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise ApiError(400, "invalid_request", "the body must be a JSON object")
    unknown = set(body) - RUN_FIELDS
    if unknown:
        raise ApiError(400, "invalid_request", "the body has unknown fields")
    task = body.get("task")
    if not isinstance(task, str) or not TASK_ID.match(task):
        raise ApiError(400, "invalid_request", "task must be a task id")
    dry_run = body.get("dry_run", True)
    if not isinstance(dry_run, bool):
        raise ApiError(400, "invalid_request", "dry_run must be true or false")
    model = body.get("model")
    if model is not None and (not isinstance(model, str) or not MODEL_NAME.match(model)):
        raise ApiError(400, "invalid_request", "model must be a model profile name")
    prompt = body.get("prompt")
    if prompt is not None and not is_variant_name(prompt):
        raise ApiError(400, "invalid_request", "prompt must be a prompt variant name")
    if prompt is not None and dry_run is not True:
        raise ApiError(400, "invalid_request", "a prompt variant is only allowed for dry runs")
    reason_text = body.get("reason", RunReason.MANUAL.value)
    try:
        reason = RunReason(reason_text) if isinstance(reason_text, str) else None
    except ValueError:
        reason = None
    if reason is None:
        raise ApiError(400, "invalid_request", "reason must be manual, mcp_debug, schedule or catch_up")
    if reason.value in SCHEDULED and body.get("dry_run") is not False:
        raise ApiError(400, "invalid_request", "schedule and catch_up runs need an explicit dry_run: false")
    hours = body.get("if_older_than_h")
    if hours is not None and (type(hours) is not int or not 1 <= hours <= 168):
        raise ApiError(400, "invalid_request", "if_older_than_h must be an integer from 1 to 168")
    return {"task": task, "dry_run": dry_run, "model": model, "reason": reason, "if_older_than_h": hours,
            "prompt": prompt}


def _idea_request(body: Any, now: datetime) -> CaptureRequest:
    """The validated body of `POST /ideas`. Messages never repeat the text."""
    if not isinstance(body, dict):
        raise ApiError(400, "invalid_request", "the body must be a JSON object")
    if set(body) - IDEA_FIELDS:
        raise ApiError(400, "invalid_request", "the body has unknown fields")
    if IDEA_FIELDS - {"dry_run"} - set(body):
        raise ApiError(400, "invalid_request", "task, id, text, source and received_at are required")
    if not isinstance(body["task"], str) or not TASK_ID.match(body["task"]):
        raise ApiError(400, "invalid_request", "task must be a task id")
    if not isinstance(body["id"], str):
        raise ApiError(400, "invalid_request", "id must be a string")
    if not isinstance(body["source"], str):
        raise ApiError(400, "invalid_request", "source must be voice or text")
    dry_run = body.get("dry_run", True)
    if not isinstance(dry_run, bool):
        raise ApiError(400, "invalid_request", "dry_run must be true or false")
    received = _datetime(body["received_at"])
    if received is None or not now - MAX_IDEA_AGE <= received <= now + timedelta(days=1):
        raise ApiError(400, "invalid_request", "received_at must be a recent ISO 8601 time with a UTC offset")
    request = CaptureRequest(task=body["task"], message_id=body["id"], text=body["text"], source=body["source"],
                             received_at=received, dry_run=dry_run)
    try:
        request.check()
    except InvalidRequest as error:
        raise ApiError(400, error.code, error.message) from None
    return request


def _prompt_fields(body: Any) -> dict[str, Any]:
    """The validated body of `PUT /tasks/{task}/prompts/{variant}`."""
    if not isinstance(body, dict):
        raise ApiError(400, "invalid_request", "the body must be a JSON object")
    unknown = set(body) - {"text", "base_sha256"}
    if unknown:
        raise ApiError(400, "invalid_request", "the body has unknown fields")
    if "text" not in body:
        raise ApiError(400, "invalid_request", "text is required")
    text = body["text"]
    if not isinstance(text, str):
        raise ApiError(422, "prompt_invalid", "text must be a string")
    base = body.get("base_sha256")
    if base is not None and not isinstance(base, str):
        raise ApiError(400, "invalid_request", "base_sha256 must be a sha256 hex digest")
    return {"text": text, "base_sha256": base}


@contextmanager
def _prompt_errors() -> Iterator[None]:
    """The file layer's errors as fixed API errors: the response never repeats a path or a file name."""
    try:
        yield
    except UnknownPrompt as error:
        raise ApiError(404, error.code, "no such prompt variant") from None
    except InvalidRequest as error:
        raise ApiError(400, error.code, error.message) from None
    except PromptInvalid as error:
        raise ApiError(422, error.code, error.message) from None
    except PromptConflict as error:
        raise ApiError(409, error.code, "the variant on disk is not the one that was read",
                       current_sha256=error.current_sha256) from None
    except RunnerError as error:  # ConfigError and ConfinementError land here too
        print(f"agent-runner serve: {error.code}: {error.message}", file=sys.stderr)
        if error.code == "prompt_write_failed":
            raise ApiError(500, error.code, "the variant could not be saved; see the server log") from None
        raise ApiError(500, "prompt_unavailable", "the prompt cannot be read; see the server log") from None


def _report_query(query: Mapping[str, str]) -> dict[str, Any]:
    """The validated query of GET /report."""
    task = query.get("task")
    if task is not None and not TASK_ID.match(task):
        raise ApiError(400, "invalid_request", "task must be a task id")
    since = parse_day(query["since"], "since") if "since" in query else None
    until = parse_day(query["until"], "until") if "until" in query else None
    if since is not None and until is not None and since > until:
        raise InvalidRequest("since must not be after until")
    return {"task": task, "since": since, "until": until, "write_runs": _flag(query.get("write_runs"))}


def _flag(text: str | None) -> bool:
    if text is None:
        return False
    if text not in ("true", "false"):
        raise ApiError(400, "invalid_request", "write_runs must be true or false")
    return text == "true"


def _query(text: str) -> dict[str, str]:
    try:
        pairs = parse_qsl(text, keep_blank_values=True, strict_parsing=bool(text), max_num_fields=10)
    except ValueError:
        raise ApiError(400, "invalid_request", "invalid query string") from None
    query: dict[str, str] = {}
    for key, value in pairs:
        if key in query:
            raise ApiError(400, "invalid_request", "a query parameter is repeated")
        query[key] = value
    return query


def _only(query: Mapping[str, str], allowed: set[str]) -> None:
    if set(query) - allowed:
        raise ApiError(400, "invalid_request", "unknown query parameter")


def _no_query(query: Mapping[str, str]) -> None:
    _only(query, set())


def _allow(method: str, expected: str) -> None:
    if method != expected:
        raise ApiError(405, "method_not_allowed", "method not allowed")


def _int(text: str | None, name: str, low: int, high: int, *, default: int) -> int:
    if text is None:
        return default
    if not text.isascii() or not text.isdigit() or not low <= int(text) <= high:
        raise ApiError(400, "invalid_request", f"{name} must be an integer from {low} to {high}")
    return int(text)


def _prompt_entry(file: PromptFile) -> dict[str, Any]:
    """A prompt of the listing; `text` only when the caller asked for the file itself."""
    entry: dict[str, Any] = {"name": file.variant or "main", "variant": file.variant, "file": file.file,
                             "sha256": file.sha256, "size": file.size,
                             "modified_at": file.modified_at.isoformat(timespec="seconds")}
    if file.text is not None:
        entry["text"] = file.text
    return entry


def _public(record: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in record.items() if key not in ("detail", "slot")}


def _fit(record: Mapping[str, Any]) -> dict[str, Any]:
    """The full record within MAX_RESPONSE_BYTES: drafts lose their bodies first, then long lists are cut."""
    full = dict(record)
    if _size(full) <= MAX_RESPONSE_BYTES:
        return full
    detail = dict(full.get("detail") or {})
    detail["drafts"] = [{**draft, "body": ""} for draft in detail.get("drafts", [])]
    detail["truncated"] = True
    full["detail"] = detail
    for key in ("urls_seen", "accepted", "rejected", "queries", "drafts"):
        if _size(full) <= MAX_RESPONSE_BYTES:
            break
        detail[key] = list(detail.get(key, []))[:50]
    if _size(full) > MAX_RESPONSE_BYTES:
        full["detail"] = {"truncated": True, "error_message": detail.get("error_message")}
    return full


def _size(document: Any) -> int:
    return len(json.dumps(document, ensure_ascii=False).encode("utf-8"))


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _no_constant(name: str) -> Any:
    raise ValueError("NaN and Infinity are not JSON")


def _datetime(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None
