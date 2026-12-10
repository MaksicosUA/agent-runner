"""Builds the ModelClient for a models.yaml profile.

Keys are read from the environment variable the profile names, never from models.yaml.
"""

import os
from collections.abc import Mapping

import httpx2

from .domain import ModelProfile
from .errors import ModelError
from .interfaces import ModelClient
from .model_anthropic import AnthropicClient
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
) -> ModelClient:
    """The adapter for the profile's provider; the result also has `aclose()` and works as `async with`."""
    if profile.provider == "anthropic":
        api_key = resolve_api_key(profile, environ)
        if api_key is None:
            raise ModelError(f"model profile {profile.name} has no api_key_env", code="model_key_missing")
        return AnthropicClient(profile, api_key=api_key, transport=transport, read_timeout=read_timeout)
    if profile.provider != "openai-compatible":
        raise ModelError(
            f"provider {profile.provider} of model profile {profile.name} has no adapter",
            code="model_provider_unavailable",
        )
    return OpenAICompatibleClient(
        profile,
        api_key=resolve_api_key(profile, environ),
        transport=transport,
        read_timeout=read_timeout,
    )
