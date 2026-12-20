"""Whether a failed ``httpx.post`` had already sent its request."""

from __future__ import annotations

from typing import Any

import httpx

_BEFORE_SENDING = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    httpx.ProxyError,
    httpx.UnsupportedProtocol,
    httpx.LocalProtocolError,
)
# What httpx raises outside its own HTTPError: a URL or value it cannot encode, a proxy setting
# it rejects, a CA file it cannot read, and a redirect it cannot parse.
_BARE = (httpx.InvalidURL, ValueError, OSError)

POST_ERRORS = (httpx.HTTPError, *_BARE)


def was_sent(exc: Exception, url: str, *, headers: dict[str, str], json: Any) -> bool:
    """``False`` only when the failure is known to precede sending."""
    if isinstance(exc, httpx.HTTPError):
        return not isinstance(exc, _BEFORE_SENDING)
    # Repeat what comes before sending: failing the same way again means it got no further.
    try:
        with httpx.Client() as client:
            request = client.build_request("POST", url, headers=headers, json=json)
        request.url.raw_host.decode("ascii").encode("idna")  # as the host lookup does
    except Exception as again:
        return repr(again) != repr(exc)
    return True
