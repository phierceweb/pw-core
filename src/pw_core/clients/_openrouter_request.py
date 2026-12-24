"""Build an OpenRouter chat-completion request body."""

from __future__ import annotations

import os
from typing import Any

from pw_foundation.exceptions import ConfigurationError

_CONNECT_TIMEOUT_ENV_VAR = "OPENROUTER_CONNECT_TIMEOUT_S"
_DATA_COLLECTION_ENV_VAR = "OPENROUTER_DATA_COLLECTION"


def data_collection_from_env() -> str | None:
    """The environment's provider data policy, ``allow`` or ``deny``; None when unset."""
    value = os.environ.get(_DATA_COLLECTION_ENV_VAR, "").strip().lower()
    if value not in ("", "allow", "deny"):
        raise ConfigurationError(
            f"{_DATA_COLLECTION_ENV_VAR} must be 'allow' or 'deny', not {value!r}."
        )
    return value or None


def build_body(
    messages: list[dict],
    model: str,
    *,
    temperature: float,
    max_tokens: int,
    top_p: float,
    response_format: dict | None,
    extra: dict[str, Any],
    provider_ignore: list[str],
    data_collection: str | None,
) -> dict[str, Any]:
    """The JSON body: ``extra`` overrides the named fields; ``provider_ignore`` joins its own
    provider list, and ``data_collection`` applies where it names none."""
    body: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "top_p": top_p,
    }
    if response_format:
        body["response_format"] = response_format
    body.update(extra)

    # Merge provider ignore list
    if provider_ignore:
        prov = dict(body.get("provider") or {})
        prior = list(prov.get("ignore") or [])
        merged = list(dict.fromkeys(prior + provider_ignore))
        prov["ignore"] = merged
        body["provider"] = prov

    if data_collection:
        prov = dict(body.get("provider") or {})
        if prov.get("data_collection") is None:
            prov["data_collection"] = data_collection
        body["provider"] = prov
    return body
