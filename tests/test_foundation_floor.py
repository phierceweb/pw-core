"""Behaviour pw-core needs from the lowest pw-foundation it admits."""

from __future__ import annotations

import json
import os
import subprocess
import sys

_WARN = """
from pw_foundation.log import get_logger, setup_logging

setup_logging(app_logger_name="myapp")
get_logger("pw_core.llm.router").warning("floor_probe", route="summarizer")
"""


def test_a_named_app_logger_gets_pw_core_warnings(tmp_path):
    """New in pw-foundation 1.3; in a process of its own, since logging setup is process-wide."""
    path = tmp_path / "app.jsonl"
    run = subprocess.run(
        [sys.executable, "-c", _WARN],
        env={**os.environ, "LOG_FILE": str(path)},
        capture_output=True,
        text=True,
    )
    assert run.returncode == 0, run.stderr
    records = [json.loads(line) for line in path.read_text().splitlines()]
    assert [(r["event"], r["logger"], r["level"]) for r in records] == [
        ("floor_probe", "pw_core.llm.router", "warning")
    ]
