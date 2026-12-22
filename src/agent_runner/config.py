"""Configuration loading for the agent runner.

Reads task files and models.yaml, validates them against JSON schemas, and builds
frozen domain objects. Raises ConfigError on any problem.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

import yaml
from jsonschema import Draft202012Validator, ValidationError
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .domain import (
    ContextSpec,
    DedupeSpec,
    DigestSpec,
    Limits,
    ModelProfile,
    OutputSpec,
    RetentionSpec,
    SearchBounds,
    Task,
    ToolName,
)
from .errors import ConfigError
from .paths import RunnerPaths
from .schemas import MODELS_SCHEMA, TASK_SCHEMA, load_schema
from .schedule import parse_cron

MAX_CONFIG_BYTES = 64 * 1024
DEFAULT_TIMEZONE = "Europe/Kyiv"


class _UniqueKeyLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        keys = []
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if key in keys:
                raise yaml.constructor.ConstructorError(
                    None, None, f"duplicate key {key!r}", key_node.start_mark
                )
            keys.append(key)
        return super().construct_mapping(node, deep=deep)


@dataclass(frozen=True, slots=True)
class RunnerConfig:
    tasks: Mapping[str, Task]
    models: Mapping[str, ModelProfile]


def _read_yaml(path: Path) -> Any:
    if not path.is_file():
        raise ConfigError(f"{path.name}: file not found")
    try:
        if path.stat().st_size > MAX_CONFIG_BYTES:
            raise ConfigError(f"{path.name}: file is larger than 64 KiB")
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise ConfigError(f"{path.name}: not valid UTF-8") from None
    except OSError as exc:
        raise ConfigError(f"{path.name}: cannot read file ({type(exc).__name__})") from None

    try:
        data = yaml.load(text, Loader=_UniqueKeyLoader)
    except yaml.YAMLError as exc:
        problem = getattr(exc, "problem", None) or "parse error"
        raise ConfigError(f"{path.name}: invalid YAML: {problem}") from None

    if not isinstance(data, dict):
        raise ConfigError(f"{path.name}: top level must be a mapping")
    return data


# jsonschema messages for these keywords name only properties, never values.
_KEY_ONLY_KEYWORDS = frozenset({"required", "additionalProperties", "propertyNames"})


def _describe(error: ValidationError) -> str:
    """Describe a schema error without the offending value: it may be a secret pasted into the wrong field."""
    if error.validator in _KEY_ONLY_KEYWORDS:
        return error.message
    expected = repr(error.validator_value)
    if len(expected) > 80:
        expected = expected[:77] + "..."
    return f"value violates {error.validator} {expected}"


def _validate_schema(path: Path, schema: dict, document: Any) -> None:
    validator = Draft202012Validator(schema)
    errors = sorted(validator.iter_errors(document), key=lambda e: [str(p) for p in e.absolute_path])
    if errors:
        parts = []
        for error in errors[:10]:
            path_parts = list(error.absolute_path)
            pointer = "/" + "/".join(str(p) for p in path_parts) if path_parts else "/"
            parts.append(f"{pointer}: {_describe(error)}")
        raise ConfigError(f"{path.name}: " + "; ".join(parts))


def load_task(path: Path) -> Task:
    data = _read_yaml(path)
    schema = load_schema(TASK_SCHEMA)
    _validate_schema(path, schema, data)

    id_ = data["id"]
    if path.stem != id_:
        raise ConfigError(f"{path.name}: id {id_!r} must match the file name")

    tz_str = data.get("timezone", DEFAULT_TIMEZONE)
    try:
        ZoneInfo(tz_str)
    except (ZoneInfoNotFoundError, ValueError):
        raise ConfigError(f"{path.name}: unknown timezone {tz_str!r}") from None

    try:
        parse_cron(data["schedule"])
    except ValueError as exc:
        raise ConfigError(f"{path.name}: invalid schedule: {exc}") from None

    limits_data = data.get("limits", {})
    min_items = limits_data.get("min_items", 0)
    max_items = limits_data.get("max_items")
    if min_items > max_items:
        raise ConfigError(f"{path.name}: min_items must be <= max_items")

    tools_list = data.get("tools", [])
    max_extracts = limits_data.get("max_extracts", 0)
    if "web_extract" in tools_list and max_extracts < 1:
        raise ConfigError(f"{path.name}: web_extract requires max_extracts >= 1")

    search_data = data.get("search") or {}
    include_domains = set(search_data.get("include_domains", []))
    exclude_domains = set(search_data.get("exclude_domains", []))
    if include_domains & exclude_domains:
        raise ConfigError(f"{path.name}: include_domains and exclude_domains must not share a domain")

    retention_data = data.get("retention", {})
    retention_days = retention_data.get("days")
    archive_folder = retention_data.get("archive_folder")
    if retention_days is None and archive_folder is not None:
        raise ConfigError(f"{path.name}: retention.days is null, archive_folder must be absent")
    if retention_days is not None and archive_folder != f"09_archive/agent-feeds/{id_}":
        raise ConfigError(f"{path.name}: retention.archive_folder must equal 09_archive/agent-feeds/{id_}")

    limits = Limits(
        max_items=max_items,
        max_searches=limits_data.get("max_searches"),
        min_items=min_items,
        max_extracts=max_extracts,
        max_turns=limits_data.get("max_turns", 20),
        max_runtime_seconds=limits_data.get("max_runtime_seconds", 900),
        max_total_tokens=limits_data.get("max_total_tokens", 200_000),
    )

    output_data = data.get("output", {})
    digest_data = output_data.get("digest")
    if digest_data is None:
        digest = DigestSpec(enabled=False)
    else:
        if "folder" in digest_data:
            digest = DigestSpec(enabled=digest_data["enabled"], folder=digest_data["folder"])
        else:
            digest = DigestSpec(enabled=digest_data["enabled"])

    sink = output_data.get("sink", "vault")
    if sink == "workroute":
        if digest.enabled:
            raise ConfigError(f"{path.name}: output.digest must be disabled for the workroute sink")
        if retention_days is not None:
            raise ConfigError(f"{path.name}: retention.days must be null for the workroute sink")

    context_data = data["context"]
    profile_source = context_data.get("profile_source", "vault")
    if profile_source == "workroute":
        if sink != "workroute":
            raise ConfigError(f"{path.name}: context.profile_source workroute needs output.sink workroute")
        if context_data.get("profile") is not None:
            raise ConfigError(f"{path.name}: context.profile must be null with profile_source workroute")

    output = OutputSpec(
        note_type=output_data["note_type"],
        status=output_data["status"],
        folder=output_data["folder"],
        tags=tuple(output_data.get("tags", [])),
        projects=tuple(output_data.get("projects", [])),
        digest=digest,
        sink=sink,
    )

    return Task(
        id=id_,
        title=data["title"],
        enabled=data["enabled"],
        schedule=data["schedule"],
        timezone=tz_str,
        model=data["model"],
        prompt=data["prompt"],
        context=ContextSpec(
            profile=context_data.get("profile"),
            history_days=context_data["history_days"],
            notes=tuple(context_data.get("notes", [])),
            profile_source=profile_source,
        ),
        tools=frozenset(ToolName(t) for t in data.get("tools", [])),
        search=SearchBounds(
            time_range=search_data.get("time_range"),
            topic=search_data.get("topic"),
            depth=search_data.get("depth"),
            language=search_data.get("language"),
            country=search_data.get("country"),
            max_results=search_data.get("max_results"),
            include_domains=tuple(search_data.get("include_domains", [])),
            exclude_domains=tuple(search_data.get("exclude_domains", [])),
            min_interval_seconds=search_data.get("min_interval_seconds", 0),
        ),
        limits=limits,
        output=output,
        dedupe=DedupeSpec(
            keys=tuple(data["dedupe"]["keys"]),
            window_days=data["dedupe"]["window_days"],
        ),
        retention=RetentionSpec(
            days=retention_days,
            archive_folder=archive_folder,
        ),
        source_path=path,
    )


def load_tasks(tasks_dir: Path) -> dict[str, Task]:
    if not tasks_dir.is_dir():
        raise ConfigError("tasks directory not found")
    tasks = {}
    for entry in sorted(tasks_dir.iterdir()):
        if entry.is_file() and entry.suffix == ".yaml" and not entry.name.startswith("."):
            tasks[entry.stem] = load_task(entry)
    return dict(sorted(tasks.items()))


def load_models(models_file: Path) -> dict[str, ModelProfile]:
    data = _read_yaml(models_file)
    schema = load_schema(MODELS_SCHEMA)
    _validate_schema(models_file, schema, data)

    models = {}
    for name, profile in data.items():
        models[name] = ModelProfile(
            name=name,
            provider=profile["provider"],
            model=profile["model"],
            base_url=profile.get("base_url"),
            structured_output=profile.get("structured_output"),
            max_output_tokens=profile.get("max_output_tokens"),
            api_key_env=profile.get("api_key_env"),
        )
    return dict(sorted(models.items()))


def load_config(paths: RunnerPaths) -> RunnerConfig:
    models = load_models(paths.models_file)
    tasks = load_tasks(paths.tasks_dir)
    for task in tasks.values():
        if task.model not in models:
            raise ConfigError(f"{task.source_path.name}: unknown model profile {task.model!r}")
    return RunnerConfig(
        tasks=MappingProxyType(tasks),
        models=MappingProxyType(models),
    )
