"""Build an OpenRouter chat-completion request body."""

from __future__ import annotations

from typing import Any

_CONNECT_TIMEOUT_ENV_VAR = "OPENROUTER_CONNECT_TIMEOUT_S"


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
) -> dict[str, Any]:
    """The JSON body: ``extra`` overrides the named fields; ``provider_ignore`` joins its own list."""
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
    return body
