"""Read an OpenRouter reply: its failures, its completion and its usage."""

from __future__ import annotations

from typing import Any

import httpx

from pw_core.clients._openrouter_errors import OpenRouterError
from pw_core.pricing import estimate_cost


def decode_reply(resp: httpx.Response, *, model: str, attempts: int) -> dict[str, Any]:
    """The reply's JSON, which holds at least one choice.

    Raises:
        OpenRouterError: a non-200 status, a body that is not JSON, an ``error`` key, no choices.
    """
    if resp.status_code != 200:
        raise OpenRouterError(
            f"OpenRouter {resp.status_code}: {resp.text[:500]}",
            context={"model": model, "status_code": resp.status_code},
        )

    try:
        data = resp.json()
    except ValueError as e:
        raise OpenRouterError(
            "OpenRouter returned a body that is not JSON",
            context={
                "model": model,
                "attempts": attempts,
                "sent": True,
                # Not resp.text, which raises for a charset that cannot decode the body.
                "body_head": resp.content[:200].decode("utf-8", "replace"),
            },
            cause=e,
        )

    if "error" in data:
        raise OpenRouterError(
            f"OpenRouter error: {data['error']}",
            context={"model": model},
        )

    choices = data.get("choices") or []
    if not choices:
        raise OpenRouterError(
            "OpenRouter returned no choices",
            context={"model": model, "body_head": resp.text[:200]},
        )
    return data


def read_completion(data: dict[str, Any], *, model: str, elapsed_ms: int) -> tuple[str, dict]:
    """``(content, usage)`` of the first choice; ``chat()`` documents the ``usage`` keys."""
    choice = data["choices"][0]
    raw_content = (choice.get("message") or {}).get("content")
    content = raw_content if isinstance(raw_content, str) else ""
    usage_raw = data.get("usage") or {}
    prompt_details = usage_raw.get("prompt_tokens_details") or {}
    completion_details = usage_raw.get("completion_tokens_details") or {}

    # Prefer OpenRouter's server-reported cost; fall back to a local
    # estimate only when a route doesn't surface one.
    server_cost = usage_raw.get("cost")

    cache_read = int(usage_raw.get("cache_read_tokens") or prompt_details.get("cached_tokens") or 0)
    cache_write = int(
        usage_raw.get("cache_write_tokens") or usage_raw.get("cache_creation_input_tokens") or 0
    )
    # OpenAI counts cached input here; pw-core's contract is uncached.
    prompt_tokens = max(0, int(usage_raw.get("prompt_tokens", 0) or 0) - cache_read)
    completion_tokens = int(usage_raw.get("completion_tokens", 0) or 0)
    usage = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "cache_read_tokens": cache_read,
        "cache_write_tokens": cache_write,
        "reasoning_tokens": (
            usage_raw.get("reasoning_tokens") or completion_details.get("reasoning_tokens") or 0
        ),
        "cost_usd": (
            server_cost
            if server_cost is not None
            # Price the recorded split, so cost_usd is reproducible from it.
            else estimate_cost(
                "openrouter",
                model,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                cache_read_tokens=cache_read,
                cache_write_tokens=cache_write,
            )
        ),
        "duration_ms": elapsed_ms,
        "system_fingerprint": data.get("system_fingerprint"),
        "finish_reason": choice.get("finish_reason"),
    }
    return content, usage
