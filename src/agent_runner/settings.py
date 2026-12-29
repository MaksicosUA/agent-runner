"""runner.yaml: the Vault location, how to start knowledge-service and seekrelay-mcp, and the Work Route
database.

Both programs are started without a shell and must be given by absolute path, so PATH cannot substitute
another program. SeekRelay settings (SearXNG address, provider keys) come from an env file next to the
configuration; that file must be a regular file owned by the current user with mode 600, and may only set
the variables seekrelay-mcp is allowed to receive. `search_server.ready_url` is optional: scheduled runs wait
until it answers (readiness.py). `workroute.db` names the Work Route database that tasks with the workroute sink
write their cards to, `workroute.profile` the user profile of the same app; only the absolute paths are checked
here, the run checks the files. `workroute.check_postings` lets the server check saved postings
(posting_service.py), `workroute.employer_model` names the model profile that checks employers
(employer_service.py). Errors name the line and the variable, never a value.
"""

from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import stat

from .config import _read_yaml, _validate_schema
from .errors import ConfigError
from .paths import RunnerPaths
from .schemas import RUNNER_SCHEMA, load_schema
from .search_mcp import PASS_THROUGH, SearchServer

MAX_ENV_FILE_BYTES = 16 * 1024
DEFAULT_KS_TIMEOUT = 120
_VARIABLE = re.compile(r"^[A-Z_][A-Z0-9_]{0,63}$")


@dataclass(frozen=True, slots=True)
class SearchServerSettings:
    command: Path
    args: tuple[str, ...] = ()
    env_file: Path | None = None
    ready_url: str | None = None

    def server(self) -> SearchServer:
        """The server description with the env file read now, so edits apply to the next run."""
        env = read_env_file(self.env_file) if self.env_file is not None else {}
        return SearchServer(command=str(self.command), args=self.args, env=env)


@dataclass(frozen=True, slots=True)
class RunnerSettings:
    knowledge_service: tuple[str, ...]
    search: SearchServerSettings
    vault_root: Path | None = None
    obsidian_root: Path | None = None
    knowledge_service_timeout: int = DEFAULT_KS_TIMEOUT
    source: Path = field(default=Path("runner.yaml"))
    workroute_db: Path | None = None
    workroute_profile: Path | None = None
    check_postings: bool = False
    employer_model: str | None = None


def load_settings(paths: RunnerPaths) -> RunnerSettings:
    path = paths.runner_file
    data = _read_yaml(path)
    _validate_schema(path, load_schema(RUNNER_SCHEMA), data)
    name = path.name

    ks = data["knowledge_service"]
    command = tuple(ks["command"])
    _absolute(Path(os.path.expanduser(command[0])), f"{name}: knowledge_service.command[0]")
    command = (os.path.expanduser(command[0]), *command[1:])

    search = data["search_server"]
    env_file = None
    if "env_file" in search:
        env_file = Path(os.path.expanduser(search["env_file"]))
        if not env_file.is_absolute():
            env_file = paths.config_dir / env_file

    vault = data.get("vault") or {}
    vault_root = _optional_path(vault.get("root"), f"{name}: vault.root")
    obsidian_root = _optional_path(vault.get("obsidian_root"), f"{name}: vault.obsidian_root")
    if vault_root is not None and obsidian_root is not None and not vault_root.is_relative_to(obsidian_root):
        raise ConfigError(f"{name}: vault.root must be inside vault.obsidian_root")

    workroute = data.get("workroute") or {}
    workroute_db = _optional_path(workroute.get("db"), f"{name}: workroute.db")
    workroute_profile = _optional_path(workroute.get("profile"), f"{name}: workroute.profile")

    return RunnerSettings(
        knowledge_service=command,
        search=SearchServerSettings(
            command=_absolute(Path(os.path.expanduser(search["command"])), f"{name}: search_server.command"),
            args=tuple(search.get("args", ())),
            env_file=env_file,
            ready_url=search.get("ready_url"),
        ),
        vault_root=vault_root,
        obsidian_root=obsidian_root,
        knowledge_service_timeout=ks.get("timeout_s", DEFAULT_KS_TIMEOUT),
        source=path,
        workroute_db=workroute_db,
        workroute_profile=workroute_profile,
        check_postings=workroute.get("check_postings", False),
        employer_model=workroute.get("employer_model"),
    )


def read_env_file(path: Path) -> dict[str, str]:
    """KEY=VALUE lines; blank lines and `#` comments are skipped, one pair of matching quotes is removed."""
    name = path.name
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except FileNotFoundError:
        raise ConfigError(f"{name}: file not found") from None
    except OSError as exc:
        raise ConfigError(f"{name}: cannot open ({type(exc).__name__})") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ConfigError(f"{name}: not a regular file")
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ConfigError(f"{name}: must belong to the current user and have mode 600")
        if info.st_size > MAX_ENV_FILE_BYTES:
            raise ConfigError(f"{name}: larger than 16 KiB")
        data = os.read(fd, MAX_ENV_FILE_BYTES + 1)
    finally:
        os.close(fd)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ConfigError(f"{name}: not valid UTF-8") from None

    values: dict[str, str] = {}
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not _VARIABLE.match(key):
            raise ConfigError(f"{name}: line {number}: expected NAME=value")
        if not PASS_THROUGH.match(key):
            raise ConfigError(f"{name}: line {number}: {key} is not a SeekRelay setting")
        if key in values:
            raise ConfigError(f"{name}: line {number}: {key} is set twice")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        if "\x00" in value:
            raise ConfigError(f"{name}: line {number}: NUL character")
        values[key] = value
    return values


def _absolute(path: Path, where: str) -> Path:
    if not path.is_absolute():
        raise ConfigError(f"{where} must be an absolute path")
    return path


def _optional_path(value: str | None, where: str) -> Path | None:
    return None if value is None else _absolute(Path(os.path.expanduser(value)), where)
