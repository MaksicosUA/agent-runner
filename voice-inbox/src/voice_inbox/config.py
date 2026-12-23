"""Settings and the private files next to them.

`config.toml` holds nothing secret. The bot token, the chat id and the API token are single-line files of
mode 600: a wrong owner, wider rights or a symlink stop the service. No message here repeats a value.
"""

from dataclasses import dataclass, fields
import ipaddress
import os
from pathlib import Path
import re
import secrets
import stat
import tomllib
from typing import Any

BOT_TOKEN = re.compile(r"^[0-9]{5,20}:[A-Za-z0-9_-]{30,80}$")
API_TOKEN = re.compile(r"^[A-Za-z0-9_-]{43,128}$")
CHAT_ID = re.compile(r"^[1-9][0-9]{0,19}$")  # a private chat has the positive id of its user
SHA256 = re.compile(r"^[0-9a-f]{64}$")
MAX_PRIVATE_FILE_BYTES = 256
MAX_CONFIG_BYTES = 64 * 1024
MAX_VOCABULARY = 200


class ConfigError(Exception):
    """A setting or a private file is missing or wrong. The text names it and never shows its value."""


@dataclass(frozen=True, slots=True)
class Settings:
    model: Path
    model_sha256: str | None = None
    vocabulary: tuple[str, ...] = ()
    threads: int = 2
    listen: str = "127.0.0.1:8770"
    max_voice_seconds: int = 600
    speech_timeout_seconds: int = 1200
    keep_days: int = 7
    preview_chars: int = 500


_RANGES = {
    "threads": (1, 16), "max_voice_seconds": (1, 3600), "speech_timeout_seconds": (10, 7200),
    "keep_days": (1, 365), "preview_chars": (50, 3500),
}


@dataclass(frozen=True, slots=True)
class Paths:
    config_dir: Path
    data_dir: Path

    @property
    def config_file(self) -> Path:
        return self.config_dir / "config.toml"

    @property
    def bot_token(self) -> Path:
        return self.config_dir / "bot-token"

    @property
    def api_token(self) -> Path:
        return self.config_dir / "api-token"

    @property
    def chat_id(self) -> Path:
        return self.config_dir / "chat-id"

    @property
    def database(self) -> Path:
        return self.data_dir / "queue.sqlite3"

    @property
    def audio_dir(self) -> Path:
        return self.data_dir / "audio"

    @property
    def lock(self) -> Path:
        return self.data_dir / "service.lock"


def default_paths(config_dir: str | None = None, data_dir: str | None = None) -> Paths:
    home = Path.home()
    config = Path(config_dir).expanduser() if config_dir else home / ".config" / "voice-inbox"
    data = Path(data_dir).expanduser() if data_dir else home / ".local" / "share" / "voice-inbox"
    return Paths(config.absolute(), data.absolute())


def load_settings(path: Path) -> Settings:
    try:
        with path.open("rb") as file:
            data = file.read(MAX_CONFIG_BYTES + 1)
        if len(data) > MAX_CONFIG_BYTES:
            raise ConfigError("config.toml is too large")
        values = tomllib.loads(data.decode("utf-8"))
    except FileNotFoundError:
        raise ConfigError("config.toml not found; copy config.example.toml and edit it") from None
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise ConfigError(f"cannot read config.toml ({type(error).__name__})") from None
    return parse_settings(values)


def parse_settings(values: dict[str, Any]) -> Settings:
    unknown = set(values) - {field.name for field in fields(Settings)}
    if unknown:
        raise ConfigError("config.toml has unknown settings: " + ", ".join(sorted(unknown)))
    clean: dict[str, Any] = dict(values)
    model = values.get("model")
    if not isinstance(model, str) or not model:
        raise ConfigError("model must be the path of a GGUF file")
    clean["model"] = Path(model).expanduser()
    if not clean["model"].is_absolute():
        raise ConfigError("model must be an absolute path")
    checksum = values.get("model_sha256")
    if checksum is not None and (not isinstance(checksum, str) or not SHA256.match(checksum)):
        raise ConfigError("model_sha256 must be 64 lowercase hexadecimal digits")
    words = values.get("vocabulary", [])
    if (not isinstance(words, list) or len(words) > MAX_VOCABULARY
            or not all(isinstance(word, str) and 0 < len(word.strip()) <= 80 and word.isprintable() for word in words)):
        raise ConfigError(f"vocabulary must be a list of at most {MAX_VOCABULARY} short names")
    clean["vocabulary"] = tuple(word.strip() for word in words)
    for name, (low, high) in _RANGES.items():
        value = values.get(name, low)
        if type(value) is not int or not low <= value <= high:
            raise ConfigError(f"{name} must be a whole number from {low} to {high}")
    parse_listen(values.get("listen", "127.0.0.1:8770"))
    return Settings(**clean)


def parse_listen(value: Any) -> tuple[str, int]:
    """`address:port`, loopback only: the API hands out the user's texts."""
    host, separator, port = value.rpartition(":") if isinstance(value, str) else ("", "", "")
    try:
        address = ipaddress.IPv4Address(host)
        number = int(port) if separator and port.isascii() and port.isdigit() else 0
    except ValueError:
        raise ConfigError("listen must be a loopback address and a port, for example 127.0.0.1:8770") from None
    if not address.is_loopback or not 1 <= number <= 65535:
        raise ConfigError("listen must be a loopback address and a port, for example 127.0.0.1:8770")
    return str(address), number


def read_private(path: Path, pattern: re.Pattern[str], hint: str) -> str:
    """One line from a file that belongs to this user, has mode 600 and is not a symlink."""
    name = path.name
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except FileNotFoundError:
        raise ConfigError(f"the file {name} is missing; {hint}") from None
    except OSError as error:
        raise ConfigError(f"cannot open the file {name} ({type(error).__name__})") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ConfigError(f"{name} is not a regular file")
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ConfigError(f"{name} must belong to the current user and have mode 600")
        data = os.read(fd, MAX_PRIVATE_FILE_BYTES + 1)
    finally:
        os.close(fd)
    value = data.decode("ascii", "replace").strip()
    if len(data) > MAX_PRIVATE_FILE_BYTES or not pattern.fullmatch(value):
        raise ConfigError(f"the file {name} does not hold a valid value; {hint}")
    return value


def write_private(path: Path, value: str, *, replace: bool = False) -> None:
    """Write one line with mode 600. The file appears complete or not at all."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        try:
            os.write(fd, value.encode("ascii") + b"\n")
            os.fsync(fd)
        finally:
            os.close(fd)
        if replace:
            os.replace(temporary, path)
        else:
            os.link(temporary, path)  # unlike a rename, this fails when the file exists
    except FileExistsError:
        raise ConfigError(f"the file {path.name} already exists; use --force to replace it") from None
    finally:
        temporary.unlink(missing_ok=True)


def read_bot_token(paths: Paths) -> str:
    return read_private(paths.bot_token, BOT_TOKEN, "run `voice-inbox set-token`")


def read_api_token(paths: Paths) -> str:
    return read_private(paths.api_token, API_TOKEN, "run `voice-inbox api-token`")


def read_chat_id(paths: Paths) -> int:
    return int(read_private(paths.chat_id, CHAT_ID, "run `voice-inbox pair`"))
