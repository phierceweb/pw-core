"""
OpenRouter API client.

Thin wrapper around the OpenAI-compatible chat completions endpoint:
  - Configurable per-request timeout
  - Provider ignore list and data policy
  - Usage tracking (tokens + cost + duration)
  - Module-level singleton with lazy init

Usage::

    from pw_core.clients.openrouter import get_client

    client = get_client()
    content, usage = client.chat(
        messages=[{"role": "user", "content": "Hello"}],
        model="anthropic/claude-sonnet-4.6",
    )
"""

from __future__ import annotations

import time
from typing import Any

try:
    import httpx
except ImportError as e:  # pragma: no cover - exercised by bare-install CI
    from pw_core._extras import extra_import_error

    raise extra_import_error("llm", "httpx", feature="pw_core.clients.openrouter") from e

from pw_foundation.exceptions import ClientError as ClientError
from pw_foundation.log import get_logger
from pw_core.clients._auth_header import send_with_key
from pw_core.clients._httpx_sent import POST_ERRORS, was_sent
from pw_core.clients._httpx_timeout import fired_after, httpx_timeout
from pw_core.clients._openrouter_errors import OpenRouterError as OpenRouterError
from pw_core.clients._openrouter_preflight import check_connection
from pw_core.clients._openrouter_reply import decode_reply, read_completion
from pw_core.clients._openrouter_request import (
    _CONNECT_TIMEOUT_ENV_VAR as _CONNECT_TIMEOUT_ENV_VAR,
    build_body,
    data_collection_from_env,
)
from pw_core.clients._openrouter_retry import (
    _RETRY_AFTER_CAP_SECONDS as _RETRY_AFTER_CAP_SECONDS,
    _RETRY_BACKOFF_SECONDS as _RETRY_BACKOFF_SECONDS,
    _RETRY_JITTER_FRACTION as _RETRY_JITTER_FRACTION,
    _RETRYABLE_ERRORS as _RETRYABLE_ERRORS,
    _RETRYABLE_STATUS_CODES as _RETRYABLE_STATUS_CODES,
    _retry_delay as _retry_delay,
)
from pw_core.pricing import estimate_cost as estimate_cost

_log = get_logger(__name__)


# Wall-clock cap for ``preflight()`` — should be much shorter than the
# per-request default. The whole point is to fail fast on a missing
# API key or unreachable host.
DEFAULT_PREFLIGHT_TIMEOUT_SECONDS = 30


class OpenRouterClient:
    """Client for the OpenRouter chat completions API.

    Args:
        api_key: OpenRouter API key. Required.
        base_url: API base URL (default: https://openrouter.ai/api/v1).
        app_name: Application name sent in X-Title header.
        app_url: Application URL sent in HTTP-Referer header.
        provider_ignore: List of providers to exclude from routing.
        request_timeout: Per-request socket timeout in seconds.

    ``OPENROUTER_DATA_COLLECTION`` is read here, once, so a client built by hand has it too.
    """

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = "https://openrouter.ai/api/v1",
        app_name: str = "",
        app_url: str = "",
        provider_ignore: list[str] | None = None,
        request_timeout: int = 120,
        retry: int = 0,
    ) -> None:
        if not api_key:
            raise OpenRouterError("OPENROUTER_API_KEY not set. Add it to .env.")
        self.data_collection = data_collection_from_env()
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.app_name = app_name
        self.app_url = app_url
        self.provider_ignore = provider_ignore or []
        self.request_timeout = request_timeout
        self.retry = retry

    def _headers(self) -> dict[str, str]:
        h: dict[str, str] = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        if self.app_url:
            h["HTTP-Referer"] = self.app_url
        if self.app_name:
            h["X-Title"] = self.app_name
        return h

    def chat(
        self,
        messages: list[dict],
        model: str,
        temperature: float = 0.2,
        max_tokens: int = 4096,
        top_p: float = 1.0,
        response_format: dict | None = None,
        timeout: int | None = None,
        **kwargs: Any,
    ) -> tuple[str, dict]:
        """Send a chat completion request.

        Returns:
            (content, usage) where usage has keys:
            prompt_tokens, completion_tokens, cache_read_tokens,
            cache_write_tokens, reasoning_tokens, cost_usd, duration_ms,
            system_fingerprint.
        """
        body = build_body(
            messages,
            model,
            temperature=temperature,
            max_tokens=max_tokens,
            top_p=top_p,
            response_format=response_format,
            extra=kwargs,
            provider_ignore=self.provider_ignore,
            data_collection=self.data_collection,
        )

        req_timeout = timeout or self.request_timeout

        url = f"{self.base_url}/chat/completions"

        # Retryable: _RETRYABLE_ERRORS and _RETRYABLE_STATUS_CODES. A transport failure after
        # sending is not — the completion may already be generated and billed.
        resp = None
        elapsed_ms = 0
        timeout_cfg = httpx_timeout(req_timeout, env_var=_CONNECT_TIMEOUT_ENV_VAR)
        for attempt in range(self.retry + 1):
            t0 = time.monotonic()
            try:
                resp = send_with_key(
                    httpx.post,
                    url,
                    headers=self._headers(),
                    key_header="Authorization",
                    json=body,
                    timeout=timeout_cfg,
                )
            except POST_ERRORS as e:
                timed_out = isinstance(e, httpx.TimeoutException)
                limit = fired_after(timeout_cfg, e)
                if isinstance(e, _RETRYABLE_ERRORS) and attempt < self.retry:
                    delay = _retry_delay(attempt)
                    _log.warning(
                        "openrouter_retry_timeout" if timed_out else "openrouter_retry_connect",
                        attempt=attempt + 1,
                        of=self.retry + 1,
                        model=model,
                        timeout=limit,
                        delay_s=round(delay, 2),
                    )
                    time.sleep(delay)
                    continue
                what = f"timed out after {limit}s" if timed_out else "failed"
                raise OpenRouterError(
                    f"Request {what} (after {attempt + 1} attempt(s)): {e}",
                    context={
                        "model": model,
                        "timeout": limit,
                        "attempts": attempt + 1,
                        "sent": was_sent(e, url, headers=self._headers(), json=body),
                    },
                    cause=e,
                )
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            if resp.status_code in _RETRYABLE_STATUS_CODES and attempt < self.retry:
                delay = _retry_delay(
                    attempt,
                    resp.headers.get("Retry-After") if resp.status_code == 429 else None,
                )
                _log.warning(
                    "openrouter_retry_status",
                    attempt=attempt + 1,
                    of=self.retry + 1,
                    model=model,
                    status_code=resp.status_code,
                    body_head=resp.text[:200],
                    delay_s=round(delay, 2),
                )
                time.sleep(delay)
                continue
            break  # success or non-retryable failure — fall through

        if resp is None:
            # Only reachable when retry < 0 leaves the attempt loop unentered.
            raise OpenRouterError(
                f"no request attempted (retry={self.retry}); retry must be >= 0",
                context={"model": model, "retry": self.retry},
            )

        data = decode_reply(resp, model=model, attempts=attempt + 1)
        content, usage = read_completion(data, model=model, elapsed_ms=elapsed_ms)
        if usage["finish_reason"] == "length":
            _log.warning(
                "openrouter_truncated",
                model=model,
                max_tokens=max_tokens,
                completion_tokens=usage["completion_tokens"],
            )

        # Citation URLs (Perplexity routes) ride in usage so content stays
        # exactly what the model returned (raw_response / cache hold it).
        citations = data.get("citations") or []
        if citations:
            usage["citations"] = list(citations)

        return content, usage

    def preflight(self, *, timeout: int = DEFAULT_PREFLIGHT_TIMEOUT_SECONDS) -> None:
        """Smoke-test API key + connectivity before launching a batch.

        Hits the cheap ``GET /models`` endpoint instead of burning an
        LLM call. Returns ``None`` on success; raises
        :class:`OpenRouterError` with an actionable remediation message
        on any failure (auth lapse, network, rate-limit, server error).

        The raised error carries ``context["preflight"] = True`` so log
        filters can distinguish preflight failures from per-call failures.

        Args:
            timeout: Wall-clock cap (seconds) for the smoke call. Defaults
                to :data:`DEFAULT_PREFLIGHT_TIMEOUT_SECONDS` — preflight
                should complete in single-digit seconds; if it doesn't,
                something is worth knowing about.
        """
        resp = check_connection(self, timeout=timeout)
        _log.info(
            "openrouter_preflight_ok",
            base_url=self.base_url,
            status_code=resp.status_code,
        )


# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------

_client: OpenRouterClient | None = None


def get_client(
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    app_name: str | None = None,
    app_url: str | None = None,
    provider_ignore: list[str] | None = None,
    request_timeout: int | None = None,
    retry: int = 0,
) -> OpenRouterClient:
    """Return the module-level singleton, creating it on first call.

    All arguments are optional — on first call, reads from env vars if not
    provided. Subsequent calls return the cached instance (args ignored).
    Use :func:`new_client` for a fresh, independently-configured instance.
    """
    global _client
    if _client is None:
        _client = new_client(
            api_key=api_key,
            base_url=base_url,
            app_name=app_name,
            app_url=app_url,
            provider_ignore=provider_ignore,
            request_timeout=request_timeout,
            retry=retry,
        )
    return _client


def new_client(
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    app_name: str | None = None,
    app_url: str | None = None,
    provider_ignore: list[str] | None = None,
    request_timeout: int | None = None,
    retry: int = 0,
) -> OpenRouterClient:
    """Construct a fresh client with the same env-var resolution as
    :func:`get_client`, but no caching — every call returns a new instance.

    The escape hatch from the singleton's first-call-wins semantics: use it
    (directly, or via per-backend ``client_kwargs`` in the model router)
    when different agents need differently-tuned clients in one process.
    """
    import os

    return OpenRouterClient(
        api_key=api_key or os.environ.get("OPENROUTER_API_KEY", ""),
        base_url=base_url or os.environ.get("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1"),
        app_name=app_name or os.environ.get("APP_NAME", ""),
        app_url=app_url or os.environ.get("APP_URL", ""),
        provider_ignore=provider_ignore
        or [
            s.strip()
            for s in os.environ.get("OPENROUTER_PROVIDER_IGNORE", "").split(",")
            if s.strip()
        ],
        request_timeout=request_timeout or int(os.environ.get("REQUEST_TIMEOUT", "120")),
        retry=retry,
    )


def reset_client() -> None:
    """Reset the singleton (useful for testing)."""
    global _client
    _client = None
