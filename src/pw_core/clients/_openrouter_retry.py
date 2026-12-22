"""Which OpenRouter failures are safe to re-send, and how long to wait first."""

from __future__ import annotations

import math
import random

import httpx

# Status codes that indicate a transient failure worth retrying. 429
# is rate-limit (transient by design); 5xx is server-side. 4xx other
# than 429 are caller errors (bad request, auth, missing scope) that
# will deterministically fail every retry — don't burn API budget.
_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})

# A failure to connect: nothing was sent, and another try can succeed.
_RETRYABLE_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)

# Jitter keeps parallel workers from re-hitting a saturated rate-limit
# window in lockstep.
_RETRY_AFTER_CAP_SECONDS = 30.0
_RETRY_BACKOFF_SECONDS = 0.5
_RETRY_JITTER_FRACTION = 0.25


def _retry_delay(attempt: int, retry_after: str | None = None) -> float:
    """Seconds to wait before the next attempt — the server's ``Retry-After``
    (capped) when it's a sane number, else jittered backoff."""
    if retry_after:
        try:
            value = float(retry_after)
        except (TypeError, ValueError):
            pass
        else:
            # time.sleep rejects a negative or NaN argument.
            if not math.isnan(value):
                return max(0.0, min(value, _RETRY_AFTER_CAP_SECONDS))
    base = _RETRY_BACKOFF_SECONDS * (attempt + 1)
    return base + random.uniform(0.0, base * _RETRY_JITTER_FRACTION)
