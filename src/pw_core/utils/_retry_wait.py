"""The exponential-jitter retry wait, under whichever name tenacity gives its scale."""

from __future__ import annotations

import inspect

from tenacity import wait_exponential_jitter


def _scale_keyword(wait: type) -> str:
    # tenacity 9.2 takes ``multiplier`` and warns on ``initial``; 9.1 takes only ``initial``.
    return "multiplier" if "multiplier" in inspect.signature(wait).parameters else "initial"


_SCALE = _scale_keyword(wait_exponential_jitter)


def jitter_wait(scale: float, max_wait: float) -> wait_exponential_jitter:
    return wait_exponential_jitter(**{_SCALE: scale}, max=max_wait)
