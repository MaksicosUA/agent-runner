"""JSON schemas shipped with the package: task files (search and capture), models.yaml, runner.yaml, the only answers the agent may return
and the Work Route user profile (profile.json, owned by Work Route; a byte-identical copy lives in the work-route
repository under docs/profile/)."""

from importlib.resources import files
import json
from typing import Any


TASK_SCHEMA = "task.schema.json"
AGENT_OUTPUT_SCHEMA = "agent-output.schema.json"
MODELS_SCHEMA = "models.schema.json"
RUNNER_SCHEMA = "runner.schema.json"
PROFILE_SCHEMA = "profile.schema.json"
CAPTURE_TASK_SCHEMA = "capture-task.schema.json"
IDEA_OUTPUT_SCHEMA = "idea-output.schema.json"
_KNOWN = frozenset({
    TASK_SCHEMA, AGENT_OUTPUT_SCHEMA, MODELS_SCHEMA, RUNNER_SCHEMA, PROFILE_SCHEMA, CAPTURE_TASK_SCHEMA,
    IDEA_OUTPUT_SCHEMA,
})


def load_schema(name: str) -> dict[str, Any]:
    """Return a fresh copy of a packaged schema. Only the known names are accepted."""
    if name not in _KNOWN:
        raise ValueError(f"unknown schema: {name!r}")
    return json.loads(files(__name__).joinpath(name).read_text(encoding="utf-8"))
