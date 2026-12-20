"""Tests for merge_duplicate_prompts: one llm_prompts row per (agent, part, text)."""

from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import Column, ForeignKey, Integer, MetaData, Table, func, select
from sqlalchemy.exc import IntegrityError

from pw_core.db import transaction
from pw_core.db.types import FK_SMALL
from pw_core.llm.tracking import (
    llm_prompts,
    llm_runs,
    merge_duplicate_prompts,
    metadata,
    resolve_agent_type_id,
    resolve_llm_model_id,
    resolve_prompt_id,
)


@pytest.fixture()
def tracking_db(pw_engine):
    metadata.create_all(pw_engine)
    yield pw_engine
    metadata.drop_all(pw_engine)


def _prompt(agent: str, part: str, version: int, content: str) -> int:
    with transaction() as conn:
        result = conn.execute(
            llm_prompts.insert().values(
                agent_type_id=resolve_agent_type_id(agent),
                part=part,
                version=version,
                content=content,
                effective_date=dt.date(2026, 1, 1),
            )
        )
        return int(result.inserted_primary_key[0])


def _run(agent: str, *, system: int | None = None, user: int | None = None) -> int:
    model_id = resolve_llm_model_id("test-model")
    with transaction() as conn:
        result = conn.execute(
            llm_runs.insert().values(
                agent_type_id=resolve_agent_type_id(agent),
                model_id=model_id,
                system_prompt_id=system,
                user_prompt_id=user,
                status="success",
            )
        )
        return int(result.inserted_primary_key[0])


def _prompts() -> dict[int, tuple[str, int, str]]:
    stmt = select(
        llm_prompts.c.id, llm_prompts.c.part, llm_prompts.c.version, llm_prompts.c.content
    )
    with transaction() as conn:
        return {int(r[0]): (r[1], int(r[2]), r[3]) for r in conn.execute(stmt)}


def _cited() -> dict[int, tuple[int | None, int | None]]:
    stmt = select(llm_runs.c.id, llm_runs.c.system_prompt_id, llm_runs.c.user_prompt_id)
    with transaction() as conn:
        return {int(r[0]): (r[1], r[2]) for r in conn.execute(stmt)}


@pytest.fixture()
def duplicated(tracking_db) -> dict[str, int]:
    """``summarizer`` has one system text at versions 2, 3 and 5 and one user text at 1 and 2;
    version 4 and ``reviewer`` hold rows that share no text with them in their own group."""
    ids = {
        "sys5": _prompt("summarizer", "system", 5, "Be brief."),
        "sys2": _prompt("summarizer", "system", 2, "Be brief."),
        "sys3": _prompt("summarizer", "system", 3, "Be brief."),
        "sys4": _prompt("summarizer", "system", 4, "Be thorough."),
        "usr1": _prompt("summarizer", "user", 1, "Text: {{ x }}"),
        "usr2": _prompt("summarizer", "user", 2, "Text: {{ x }}"),
        "other": _prompt("reviewer", "system", 1, "Be brief."),
    }
    ids["run_a"] = _run("summarizer", system=ids["sys2"], user=ids["usr1"])
    ids["run_b"] = _run("summarizer", system=ids["sys3"], user=ids["usr2"])
    ids["run_c"] = _run("summarizer", system=ids["sys5"])
    ids["run_d"] = _run("summarizer", system=ids["sys4"], user=ids["usr2"])
    ids["run_e"] = _run("reviewer", system=ids["other"])
    return ids


def _expected_report(ids: dict[str, int]) -> list[dict]:
    return [
        {
            "agent_type": "summarizer",
            "part": "system",
            "kept_version": 2,
            "kept_id": ids["sys2"],
            "removed_rows": 2,
            "repointed_runs": 2,
        },
        {
            "agent_type": "summarizer",
            "part": "user",
            "kept_version": 1,
            "kept_id": ids["usr1"],
            "removed_rows": 1,
            "repointed_runs": 2,
        },
    ]


def test_keeps_the_lowest_version_and_repoints_both_columns(duplicated):
    ids = duplicated

    assert merge_duplicate_prompts() == _expected_report(ids)

    assert _prompts() == {
        ids["sys2"]: ("system", 2, "Be brief."),
        ids["sys4"]: ("system", 4, "Be thorough."),
        ids["usr1"]: ("user", 1, "Text: {{ x }}"),
        ids["other"]: ("system", 1, "Be brief."),
    }
    assert _cited() == {
        ids["run_a"]: (ids["sys2"], ids["usr1"]),
        ids["run_b"]: (ids["sys2"], ids["usr1"]),
        ids["run_c"]: (ids["sys2"], None),
        ids["run_d"]: (ids["sys4"], ids["usr1"]),
        ids["run_e"]: (ids["other"], None),
    }


def test_dry_run_returns_the_same_report_and_writes_nothing(duplicated):
    before = (_prompts(), _cited())

    assert merge_duplicate_prompts(dry_run=True) == _expected_report(duplicated)
    assert (_prompts(), _cited()) == before


def test_second_run_is_a_no_op(duplicated):
    merge_duplicate_prompts()
    after = (_prompts(), _cited())

    assert merge_duplicate_prompts() == []
    assert (_prompts(), _cited()) == after


@pytest.mark.parametrize("other", ["BE BRIEF.", "Be brief. ", "Be brïef."])
def test_near_equal_texts_are_not_merged(tracking_db, other):
    _prompt("summarizer", "system", 1, "Be brief.")
    _prompt("summarizer", "system", 2, other)

    assert merge_duplicate_prompts() == []
    assert len(_prompts()) == 2


def test_the_same_text_under_another_part_or_agent_is_kept(tracking_db):
    _prompt("summarizer", "system", 1, "Be brief.")
    _prompt("summarizer", "user", 2, "Be brief.")
    _prompt("classifier", "system", 3, "Be brief.")

    assert merge_duplicate_prompts() == []
    assert len(_prompts()) == 3


def test_a_stale_version_adds_no_row_after_a_merge(duplicated):
    """Version 3 is gone, so without text reuse the next call at 3 would put it back."""
    merge_duplicate_prompts()
    before = _prompts()

    resolved = resolve_prompt_id(
        agent_type_id=resolve_agent_type_id("summarizer"),
        part="system",
        version=3,
        content="Be brief.",
        on_change="update_unused",
    )

    assert resolved == duplicated["sys2"]
    assert _prompts() == before


def test_runs_inside_the_callers_transaction(duplicated):
    before = (_prompts(), _cited())

    with pytest.raises(RuntimeError, match="later migration step"), transaction() as conn:
        assert merge_duplicate_prompts(conn=conn) == _expected_report(duplicated)
        assert conn.execute(select(func.count()).select_from(llm_prompts)).scalar_one() == 4
        raise RuntimeError("later migration step")

    assert (_prompts(), _cited()) == before


def test_a_foreign_key_of_the_consumers_own_stops_the_merge(duplicated, pw_engine):
    extra = MetaData()
    Table(
        "llm_prompts", extra, Column("id", llm_prompts.c.id.type, primary_key=True)
    )  # target for the key only
    pins = Table(
        "pinned_prompts",
        extra,
        Column("id", Integer, primary_key=True),
        Column("prompt_id", FK_SMALL, ForeignKey("llm_prompts.id"), nullable=False),
    )
    pins.create(pw_engine)
    try:
        with transaction() as conn:
            conn.execute(pins.insert().values(id=1, prompt_id=duplicated["sys3"]))
        before = (_prompts(), _cited())

        with pytest.raises(IntegrityError):
            merge_duplicate_prompts()
        assert (_prompts(), _cited()) == before
    finally:
        pins.drop(pw_engine)
