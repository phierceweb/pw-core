"""Keep an API key out of the errors and logs that a failed call leaves behind."""

from __future__ import annotations

import contextlib
import re
import traceback
from collections.abc import Callable
from types import FrameType
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import httpx

REFUSED_KEY = (
    "the API key holds characters that cannot go in a header, "
    "usually leading or trailing whitespace such as a newline"
)

# What httpx and h11 refuse in a header value, and then quote in the error.
_REFUSED = re.compile(r"\A[ \t]|[^\x01-\x09\x0e-\x7f]|[ \t]\Z")


def can_be_sent(value: str) -> bool:
    """Whether httpx accepts ``value`` as a header value; only a ``str`` is judged."""
    return not (isinstance(value, str) and _REFUSED.search(value))


def send_with_key(
    method: Callable[..., httpx.Response],
    url: str,
    *,
    headers: dict[str, str],
    key_header: str,
    **kwargs: Any,
) -> httpx.Response:
    """Call ``httpx`` so that a failure carries no copy of the API key in ``key_header``.

    Raises:
        httpx.LocalProtocolError: the key cannot go in a header.
    """
    import httpx

    value = headers[key_header]
    try:
        if not can_be_sent(value):
            # Raised before httpx sees the key: it would quote it, and httpcore would log it.
            raise httpx.LocalProtocolError(REFUSED_KEY)
        return method(url, headers=headers, **kwargs)
    except BaseException as e:  # Ctrl-C while waiting for the reply included
        clear_frames_holding(value, e)
        raise
    finally:
        del headers, value  # the traceback includes this frame


def clear_frames_holding(value: str, exc: BaseException | None) -> None:
    """Drop the locals of each finished frame behind ``exc`` that holds ``value``.

    A traceback logged with its locals would show them.
    """
    waiting, seen = [exc], set()
    while waiting:
        link = waiting.pop()
        if link is None or id(link) in seen:  # ``raise e from e`` loops
            continue
        seen.add(id(link))
        waiting += [link.__cause__, link.__context__]
        for frame, _ in traceback.walk_tb(link.__traceback__):
            if _holds(frame, value):
                with contextlib.suppress(RuntimeError):  # still running
                    frame.clear()


def _holds(frame: FrameType, value: str) -> bool:
    try:
        shown = repr(frame.f_locals)
    except Exception:  # a half-built object's repr raises: no telling what it holds
        return True
    # How repr escapes a quote depends on the text around it.
    return repr(value)[1:-1].replace("\\", "") in shown.replace("\\", "")
