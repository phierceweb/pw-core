"""Browser tests: Chromium against the jobs pages, served in this process.

Opt-in: ``pip install --group e2e``, ``playwright install chromium``, ``pytest -m e2e``.
Without Playwright nothing here is collected. The database is ``pw_engine``'s per-test SQLite file.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator

import pytest

try:
    import playwright  # noqa: F401
except ImportError:
    collect_ignore_glob = ["test_*.py"]


@pytest.fixture
def pw_schema():
    from pw_core.testing.db_fixtures import framework_ddl

    return framework_ddl()


@pytest.fixture
def serve(pw_tables) -> Iterator[Callable[..., str]]:
    """Mount ``make_jobs_router(**kwargs)`` on a free port and return the base URL."""
    import uvicorn
    from fastapi import FastAPI

    from pw_core.web.jobs_admin import make_jobs_router

    running: list[tuple[uvicorn.Server, threading.Thread]] = []

    def start(**router_kwargs) -> str:
        app = FastAPI()
        app.include_router(make_jobs_router(allow_unauthenticated=True, **router_kwargs))
        server = uvicorn.Server(
            uvicorn.Config(
                app, host="127.0.0.1", port=0, log_level="warning", timeout_graceful_shutdown=2
            )
        )
        thread = threading.Thread(target=server.run, name="e2e-uvicorn", daemon=True)
        thread.start()
        running.append((server, thread))
        deadline = time.monotonic() + 30
        while not server.started:
            if time.monotonic() > deadline or not thread.is_alive():
                raise RuntimeError("uvicorn did not start")
            time.sleep(0.02)
        return f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"

    yield start
    for server, thread in running:
        server.should_exit = True
        thread.join(timeout=15)
        assert not thread.is_alive(), "uvicorn did not stop"


@pytest.fixture(scope="session")
def browser_context_args(browser_context_args):
    # A zone and a locale whose rendering cannot be mistaken for the UTC value.
    return {**browser_context_args, "locale": "en-GB", "timezone_id": "Asia/Tokyo"}


@pytest.fixture(autouse=True)
def console_problems(page, serve) -> Iterator[list[str]]:
    """Page errors and console errors. A test that causes one checks it and clears the list.

    Takes ``serve`` so the server is still up while the last events arrive.
    """
    problems: list[str] = []
    page.on("pageerror", lambda exc: problems.append(f"pageerror: {exc}"))
    page.on(
        "console",
        lambda msg: problems.append(f"console: {msg.text}") if msg.type == "error" else None,
    )
    yield problems
    page.wait_for_timeout(100)  # events reach the list only during a Playwright call
    assert problems == []
