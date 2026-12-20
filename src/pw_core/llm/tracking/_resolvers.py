"""
Thread-safe ID resolvers for the ``llm_*`` reference tables.

Mirrors ``pw_core.db.models.resolve_model_id`` (which targets the legacy
``models`` table) but writes to ``llm_models`` / ``llm_agent_types`` and
caches lookups for the lifetime of the process.

Each resolver runs its own short transaction so the INSERT IGNORE commits
before the caller opens its longer write transaction, which avoids lock
cycles between parallel writers.
"""

from __future__ import annotations

import datetime as dt
import threading
from typing import NamedTuple

from sqlalchemy import text
from sqlalchemy.engine import Connection, Row

from pw_foundation.log import get_logger
from pw_core.db.connection import transaction
from pw_core.db.dialect import insert_ignore_prefix as _insert_ignore_prefix
from pw_core.db.dialect import insert_ignore_suffix as _insert_ignore_suffix

logger = get_logger(__name__)

_PROMPT_ATTEMPTS = 3

_model_cache: dict[str, int] = {}
_agent_cache: dict[str, int] = {}
_lock = threading.Lock()


def resolve_llm_model_id(name: str) -> int:
    """Return the ``llm_models.id`` for ``name``, inserting a new row if needed.

    Raises ``ValueError`` on empty input — model name is required for tracking.
    """
    if not name:
        raise ValueError("model name is required")

    if name in _model_cache:
        return _model_cache[name]

    with _lock:
        if name in _model_cache:
            return _model_cache[name]
        with transaction() as conn:
            prefix = _insert_ignore_prefix(conn)
            suffix = _insert_ignore_suffix(conn)
            conn.execute(
                text(f"{prefix} INTO llm_models(name) VALUES (:n){suffix}"),
                {"n": name},
            )
            row = conn.execute(
                text("SELECT id FROM llm_models WHERE name = :n"), {"n": name}
            ).fetchone()
        if row is None:
            raise RuntimeError(f"failed to resolve llm_models id for {name!r}")
        _model_cache[name] = int(row[0])
        return _model_cache[name]


def resolve_agent_type_id(slug: str) -> int:
    """Return the ``llm_agent_types.id`` for ``slug``, inserting if needed."""
    if not slug:
        raise ValueError("agent_type slug is required")

    if slug in _agent_cache:
        return _agent_cache[slug]

    with _lock:
        if slug in _agent_cache:
            return _agent_cache[slug]
        with transaction() as conn:
            prefix = _insert_ignore_prefix(conn)
            suffix = _insert_ignore_suffix(conn)
            conn.execute(
                text(f"{prefix} INTO llm_agent_types(slug) VALUES (:s){suffix}"),
                {"s": slug},
            )
            row = conn.execute(
                text("SELECT id FROM llm_agent_types WHERE slug = :s"), {"s": slug}
            ).fetchone()
        if row is None:
            raise RuntimeError(f"failed to resolve llm_agent_types id for {slug!r}")
        _agent_cache[slug] = int(row[0])
        return _agent_cache[slug]


def resolve_prompt_id(
    *,
    agent_type_id: int,
    part: str,
    version: int,
    content: str,
    on_change: str = "keep_first",
) -> int | None:
    """Return the ``llm_prompts.id`` for a prompt text, registering it if needed.

    The row at ``(agent_type_id, part, version)`` is returned when it holds
    ``content``, and inserted when the policy below finds nothing to reuse.
    Concurrent callers with the same arguments get the same id.

    ``on_change`` says what ``version`` means once that row holds other text:

    - ``"keep_first"`` (default) — the row's identity. Return that row and
      ignore the new text; callers bump the version when text changes.

    - ``"update_unused"`` — a label for new text. Each text is registered once
      per ``(agent_type_id, part)``: if other rows already hold it, the one
      with the lowest version is returned. New text takes ``version`` when it
      is free, replaces the text of the row there when no ``llm_runs`` row
      references it, and otherwise goes in at the next free version.

    - ``"error"`` — an assertion. Raise ``ValueError``, naming the version that
      already holds the text or the next free one.

    Args:
        agent_type_id: pre-resolved via :func:`resolve_agent_type_id`.
        part: ``"system"`` | ``"user"`` | ``"full"`` (per the CHECK
            constraint on ``llm_prompts.part``).
        version: integer ≥ 1. Caller-provided cohort label.
        content: the prompt text to register. Empty content returns
            ``None`` without any DB write.
        on_change: policy when the row exists with different content.
            See above.

    Returns:
        The resulting ``llm_prompts.id``, or ``None`` when ``content`` is empty
        or, with a warning logged, when the row could not be registered.
    """
    if not content or version is None:
        return None
    if on_change not in ("keep_first", "update_unused", "error"):
        raise ValueError(f"on_change must be keep_first|update_unused|error; got {on_change!r}")

    prompt = _Prompt(agent_type_id, part, int(version), content)
    with transaction() as conn:
        found = _registered_prompt_id(conn, prompt, on_change)
    if found is not None:
        return found

    for _ in range(_PROMPT_ATTEMPTS):
        with _lock:
            with transaction() as conn:
                found = _registered_prompt_id(conn, prompt, on_change)
                if found is None:
                    _allocate_prompt(conn, prompt)
            if found is None:
                # A new transaction: under MySQL's REPEATABLE READ the one above cannot
                # see the row another process won the insert with.
                with transaction() as conn:
                    found = _registered_prompt_id(conn, prompt, on_change)
        if found is not None:
            return found

    logger.warning(
        "prompt_id_unresolved",
        agent_type_id=agent_type_id,
        part=part,
        version=prompt.version,
        on_change=on_change,
        attempts=_PROMPT_ATTEMPTS,
    )
    return None


class _Prompt(NamedTuple):
    agent_type_id: int
    part: str
    version: int
    content: str


def _registered_prompt_id(conn: Connection, prompt: _Prompt, on_change: str) -> int | None:
    """The id ``on_change`` gives without writing, or ``None`` when a row must be allocated."""
    row = _prompt_at_version(conn, prompt)
    if row is not None and (row.content == prompt.content or on_change == "keep_first"):
        return int(row.id)
    if row is not None and on_change == "error":
        registered = _prompt_with_text(conn, prompt)
        hint = (
            f"this text is already registered as version {registered.version}"
            if registered is not None
            else f"next free version is {_next_free_version(conn, prompt)}"
        )
        raise ValueError(
            f"prompt content changed for agent_type_id={prompt.agent_type_id}, "
            f"part={prompt.part!r}, version={prompt.version} — bump the version when "
            f"text changes materially, or pass on_change='update_unused' ({hint})"
        )
    if on_change == "update_unused":
        registered = _prompt_with_text(conn, prompt)
        if registered is not None:
            return int(registered.id)
    return None


def _allocate_prompt(conn: Connection, prompt: _Prompt) -> None:
    """Store text that no row holds: at its version, in place, or at the next free version."""
    row = _prompt_at_version(conn, prompt)
    if row is None:
        _insert_prompt(conn, prompt)
        return
    cited = conn.execute(
        text(
            "SELECT 1 FROM llm_runs WHERE system_prompt_id = :pid OR user_prompt_id = :pid LIMIT 1"
        ),
        {"pid": row.id},
    ).fetchone()
    if cited is None:
        conn.execute(
            text("UPDATE llm_prompts SET content = :content WHERE id = :pid"),
            {"content": prompt.content, "pid": row.id},
        )
    else:
        _insert_prompt(conn, prompt._replace(version=_next_free_version(conn, prompt)))


def _prompt_at_version(conn: Connection, prompt: _Prompt) -> Row | None:
    return conn.execute(
        text(
            "SELECT id, version, content FROM llm_prompts "
            "WHERE agent_type_id = :aid AND part = :part AND version = :ver"
        ),
        {"aid": prompt.agent_type_id, "part": prompt.part, "ver": prompt.version},
    ).fetchone()


def _prompt_with_text(conn: Connection, prompt: _Prompt) -> Row | None:
    """The lowest-version row of this ``(agent, part)`` holding exactly this text."""
    rows = conn.execute(
        text(
            "SELECT id, version, content FROM llm_prompts "
            "WHERE agent_type_id = :aid AND part = :part AND content = :content "
            "ORDER BY version"
        ),
        {"aid": prompt.agent_type_id, "part": prompt.part, "content": prompt.content},
    ).fetchall()
    # A case-insensitive MySQL collation also matches near-equal texts.
    return next((row for row in rows if row.content == prompt.content), None)


def _next_free_version(conn: Connection, prompt: _Prompt) -> int:
    highest = conn.execute(
        text("SELECT MAX(version) FROM llm_prompts WHERE agent_type_id = :aid AND part = :part"),
        {"aid": prompt.agent_type_id, "part": prompt.part},
    ).scalar()
    return int(highest or 0) + 1


def _insert_prompt(conn: Connection, prompt: _Prompt) -> None:
    conn.execute(
        text(
            f"{_insert_ignore_prefix(conn)} INTO llm_prompts "
            "(agent_type_id, part, version, content, effective_date) "
            f"VALUES (:aid, :part, :ver, :content, :eff){_insert_ignore_suffix(conn)}"
        ),
        {
            "aid": prompt.agent_type_id,
            "part": prompt.part,
            "ver": prompt.version,
            "content": prompt.content,
            "eff": dt.date.today().isoformat(),
        },
    )


def clear_caches() -> None:
    """Drop all cached resolver state. For tests."""
    with _lock:
        _model_cache.clear()
        _agent_cache.clear()
