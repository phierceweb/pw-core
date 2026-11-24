"""The connect bound the httpx clients send, resolved from an env var."""

from __future__ import annotations

import pytest

from pw_core.clients._httpx_timeout import httpx_timeout

ENV = "PW_TEST_CONNECT_TIMEOUT_S"


@pytest.mark.parametrize(
    ("value", "connect"),
    [
        (None, 10),
        ("3", 3),
        ("300", 120),  # never past the request timeout
        ("0", 120),
        ("-1", 120),
        ("abc", 10),
        ("2.5", 10),
        ("", 10),
    ],
)
def test_connect_bound_from_env(monkeypatch, value, connect):
    if value is None:
        monkeypatch.delenv(ENV, raising=False)
    else:
        monkeypatch.setenv(ENV, value)
    timeout = httpx_timeout(120, env_var=ENV)
    assert (timeout.connect, timeout.read, timeout.write, timeout.pool) == (connect, 120, 120, 120)


def test_no_request_timeout_keeps_the_connect_bound(monkeypatch):
    monkeypatch.delenv(ENV, raising=False)
    timeout = httpx_timeout(None, env_var=ENV)
    assert (timeout.connect, timeout.read) == (10, None)
