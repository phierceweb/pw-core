"""The ``httpx.Timeout`` the httpx clients send: a connect bound within the request timeout."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pw_foundation.utils.env import resolve_int

if TYPE_CHECKING:
    import httpx

_CONNECT_TIMEOUT_S_DEFAULT = 10


def httpx_timeout(total: float | None, *, env_var: str) -> httpx.Timeout:
    """``total`` seconds for the request, at most ``env_var`` seconds of them to connect.

    ``env_var`` at ``0`` or less turns the separate bound off.
    """
    import httpx

    connect = resolve_int(None, env_var, default=_CONNECT_TIMEOUT_S_DEFAULT)
    if connect <= 0:
        return httpx.Timeout(total)
    return httpx.Timeout(total, connect=connect if total is None else min(connect, total))


def fired_after(timeout: httpx.Timeout, exc: Exception) -> float | None:
    """Seconds of the bound that raised ``exc``: the connect bound for a connect timeout, else
    the request timeout."""
    import httpx

    return timeout.connect if isinstance(exc, httpx.ConnectTimeout) else timeout.read
