"""Check an OpenRouter key and connection with the unbilled ``GET /models``."""

from __future__ import annotations

from typing import TYPE_CHECKING

import httpx

from pw_core.clients._auth_header import send_with_key
from pw_core.clients._httpx_timeout import httpx_timeout
from pw_core.clients._openrouter_errors import OpenRouterError
from pw_core.clients._openrouter_request import _CONNECT_TIMEOUT_ENV_VAR

if TYPE_CHECKING:
    from pw_core.clients.openrouter import OpenRouterClient


def check_connection(client: OpenRouterClient, *, timeout: int) -> httpx.Response:
    """The 200 reply; :class:`OpenRouterError` for anything else.

    Takes the client, not its headers: a frame holding them would put the API key in the traceback.
    """
    url = f"{client.base_url}/models"
    try:
        resp = send_with_key(
            httpx.get,
            url,
            headers=client._headers(),
            key_header="Authorization",
            timeout=httpx_timeout(timeout, env_var=_CONNECT_TIMEOUT_ENV_VAR),
        )
    except httpx.TimeoutException as e:
        raise OpenRouterError(
            f"OpenRouter preflight timed out after {timeout}s — "
            f"check network connectivity to {client.base_url}. "
            f"Underlying: {e}",
            context={"preflight": True, "timeout": timeout},
        )
    except httpx.HTTPError as e:
        raise OpenRouterError(
            f"OpenRouter preflight failed: {e}. Check network connectivity to {client.base_url}.",
            context={"preflight": True},
            cause=e,
        )
    _check_status(resp)
    return resp


def _check_status(resp: httpx.Response) -> None:
    """Raise :class:`OpenRouterError` for any status but 200, naming the likely cause."""
    if resp.status_code == 401 or resp.status_code == 403:
        raise OpenRouterError(
            f"OpenRouter preflight returned {resp.status_code}. "
            "Most likely OPENROUTER_API_KEY is missing, expired, or "
            "doesn't have access to this base URL.",
            context={
                "preflight": True,
                "status_code": resp.status_code,
                "body_head": resp.text[:200],
            },
        )
    if resp.status_code != 200:
        raise OpenRouterError(
            f"OpenRouter preflight returned {resp.status_code}: {resp.text[:500]}",
            context={
                "preflight": True,
                "status_code": resp.status_code,
                "body_head": resp.text[:200],
            },
        )
