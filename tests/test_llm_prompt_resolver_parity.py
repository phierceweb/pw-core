"""resolve_prompt_id against its 1.1.0 behavior: only the marked update_unused cells differ."""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from itertools import product
from typing import NamedTuple

import pytest
from sqlalchemy import select, text

from pw_core.db import transaction
from pw_core.db.dialect import insert_ignore_prefix, insert_ignore_suffix
from pw_core.llm.tracking import (
    llm_prompts,
    llm_runs,
    metadata,
    resolve_agent_type_id,
    resolve_llm_model_id,
    resolve_prompt_id,
)


def _resolve_prompt_id_1_1_0(
    *,
    agent_type_id: int,
    part: str,
    version: int,
    content: str,
    on_change: str = "keep_first",
) -> int | None:
    if not content or version is None:
        return None
    if on_change not in ("keep_first", "update_unused", "error"):
        raise ValueError(f"on_change must be keep_first|update_unused|error; got {on_change!r}")

    with transaction() as conn:
        prefix = insert_ignore_prefix(conn)
        suffix = insert_ignore_suffix(conn)

        row = conn.execute(
            text(
                """
                SELECT id, content
                  FROM llm_prompts
                 WHERE agent_type_id = :aid AND part = :part AND version = :ver
                """
            ),
            {"aid": agent_type_id, "part": part, "ver": int(version)},
        ).fetchone()

        if row is None:
            conn.execute(
                text(
                    f"{prefix} INTO llm_prompts "
                    "(agent_type_id, part, version, content, effective_date) "
                    "VALUES (:aid, :part, :ver, :content, :eff)"
                    f"{suffix}"
                ),
                {
                    "aid": agent_type_id,
                    "part": part,
                    "ver": int(version),
                    "content": content,
                    "eff": dt.date.today().isoformat(),
                },
            )
            row = conn.execute(
                text(
                    """
                    SELECT id, content
                      FROM llm_prompts
                     WHERE agent_type_id = :aid AND part = :part AND version = :ver
                    """
                ),
                {"aid": agent_type_id, "part": part, "ver": int(version)},
            ).fetchone()
            return int(row[0]) if row else None

        existing_id = int(row[0])
        existing_content = row[1] or ""
        if existing_content == content:
            return existing_id

        if on_change == "keep_first":
            return existing_id

        if on_change == "error":
            raise ValueError(
                f"prompt content changed for agent_type_id={agent_type_id}, "
                f"part={part!r}, version={version} — bump the version when "
                "text changes materially, or pass on_change='update_unused'"
            )

        used_row = conn.execute(
            text(
                "SELECT 1 FROM llm_runs WHERE system_prompt_id = :pid "
                "OR user_prompt_id = :pid LIMIT 1"
            ),
            {"pid": existing_id},
        ).fetchone()
        if used_row is None:
            conn.execute(
                text("UPDATE llm_prompts SET content = :content WHERE id = :pid"),
                {"content": content, "pid": existing_id},
            )
            return existing_id

        next_version_row = conn.execute(
            text(
                """
                SELECT COALESCE(MAX(version), 0) + 1
                  FROM llm_prompts
                 WHERE agent_type_id = :aid AND part = :part
                """
            ),
            {"aid": agent_type_id, "part": part},
        ).fetchone()
        next_version = int(next_version_row[0]) if next_version_row else int(version) + 1
        conn.execute(
            text(
                f"{prefix} INTO llm_prompts "
                "(agent_type_id, part, version, content, effective_date) "
                "VALUES (:aid, :part, :ver, :content, :eff)"
                f"{suffix}"
            ),
            {
                "aid": agent_type_id,
                "part": part,
                "ver": next_version,
                "content": content,
                "eff": dt.date.today().isoformat(),
            },
        )
        new_row = conn.execute(
            text(
                """
                SELECT id FROM llm_prompts
                 WHERE agent_type_id = :aid AND part = :part AND version = :ver
                """
            ),
            {"aid": agent_type_id, "part": part, "ver": next_version},
        ).fetchone()
        return int(new_row[0]) if new_row else None


VERSION = 5
TEXT = "the caller's text"
OTHER = "other text"

# What the row at the caller's version holds.
AT_VERSION = ("same", "missing", "unreferenced", "referenced")
# Other versions of the same (agent, part) that already hold the caller's text.
ELSEWHERE = ((), (2,), (8,), (2, 8), (8, 9))
POLICIES = ("keep_first", "update_unused", "error")


class Outcome(NamedTuple):
    returned: tuple[int, str] | None
    raised: str | None
    table: list[tuple[int, str]]


def _seed(aid: int, version: int, content: str) -> int:
    with transaction() as conn:
        result = conn.execute(
            llm_prompts.insert().values(
                agent_type_id=aid,
                part="system",
                version=version,
                content=content,
                effective_date=dt.date(2026, 1, 1),
            )
        )
        return int(result.inserted_primary_key[0])


def _outcome(
    resolver: Callable[..., int | None],
    slug: str,
    policy: str,
    at_version: str,
    elsewhere: tuple[int, ...],
) -> Outcome:
    aid = resolve_agent_type_id(slug)
    for version in elsewhere:
        _seed(aid, version, TEXT)
    if at_version != "missing":
        pid = _seed(aid, VERSION, TEXT if at_version == "same" else OTHER)
        if at_version == "referenced":
            mid = resolve_llm_model_id("test-model")
            with transaction() as conn:
                conn.execute(
                    llm_runs.insert().values(
                        agent_type_id=aid, model_id=mid, system_prompt_id=pid, status="success"
                    )
                )

    returned = raised = None
    try:
        returned = resolver(
            agent_type_id=aid, part="system", version=VERSION, content=TEXT, on_change=policy
        )
    except ValueError as exc:
        raised = str(exc).replace(f"agent_type_id={aid}", "agent_type_id=_")

    with transaction() as conn:
        rows = conn.execute(
            select(llm_prompts.c.id, llm_prompts.c.version, llm_prompts.c.content).where(
                llm_prompts.c.agent_type_id == aid
            )
        ).fetchall()
    table = {int(r[0]): (int(r[1]), r[2]) for r in rows}
    return Outcome(
        returned=table[returned] if returned is not None else None,
        raised=raised,
        table=sorted(table.values()),
    )


@pytest.fixture()
def tracking_db(pw_engine):
    metadata.create_all(pw_engine)
    yield pw_engine
    metadata.drop_all(pw_engine)


def test_only_update_unused_with_the_text_elsewhere_differs(tracking_db):
    differing = set()
    for n, (policy, at_version, elsewhere) in enumerate(product(POLICIES, AT_VERSION, ELSEWHERE)):
        cell = (policy, at_version, elsewhere)
        old = _outcome(_resolve_prompt_id_1_1_0, f"old_{n}", *cell)
        new = _outcome(resolve_prompt_id, f"new_{n}", *cell)
        if old.raised is not None:
            assert new.raised is not None and new.raised.startswith(old.raised), cell
            old, new = old._replace(raised=None), new._replace(raised=None)
        if new != old:
            differing.add(cell)
            before = {(version, TEXT) for version in elsewhere}
            if at_version != "missing":
                before.add((VERSION, OTHER))
            assert new.returned == (min(elsewhere), TEXT), cell
            assert new.table == sorted(before), cell

    assert differing == {
        ("update_unused", at_version, elsewhere)
        for at_version in ("missing", "unreferenced", "referenced")
        for elsewhere in ELSEWHERE
        if elsewhere
    }
