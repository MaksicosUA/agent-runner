"""Builds the ModelClient for a models.yaml profile.

Keys are read from the environment variable the profile names, never from models.yaml. The `anthropic`
provider is accepted by the schema but has no adapter yet (deferred by the operator in A3-8): asking for
it fails with `model_provider_unavailable` before any request is made.
"""

import os
from collections.abc import Mapping

import httpx2

from .domain import ModelProfile
from .errors import ModelError
from .model_openai import DEFAULT_READ_TIMEOUT, OpenAICompatibleClient


def resolve_api_key(profile: ModelProfile, environ: Mapping[str, str] | None = None) -> str | None:
    """The key from `api_key_env`, or None when the profile needs no key. The message names the variable,
    never its value."""
    if profile.api_key_env is None:
        return None
    env = os.environ if environ is None else environ
    value = env.get(profile.api_key_env, "")
    if not value.strip():
        raise ModelError(
            f"environment variable {profile.api_key_env} for model profile {profile.name} is not set",
            code="model_key_missing",
        )
    return value.strip()


def make_model_client(
    profile: ModelProfile,
    *,
    environ: Mapping[str, str] | None = None,
    transport: httpx2.AsyncBaseTransport | None = None,
    read_timeout: float = DEFAULT_READ_TIMEOUT,
) -> OpenAICompatibleClient:
    if profile.provider != "openai-compatible":
        raise ModelError(
            f"provider {profile.provider} of model profile {profile.name} has no adapter yet",
            code="model_provider_unavailable",
        )
    return OpenAICompatibleClient(
        profile,
        api_key=resolve_api_key(profile, environ),
        transport=transport,
        read_timeout=read_timeout,
    )
