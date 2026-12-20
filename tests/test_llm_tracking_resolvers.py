"""Tests for pw_core.llm.tracking._resolvers.

Covers:
  - resolve_agent_type_id / resolve_llm_model_id: lookup + insert + cache
  - resolve_prompt_id: first-seen INSERT, cache reuse, the three on_change
    policies (keep_first, update_unused, error), and concurrent callers
"""

from __future__ import annotations

import datetime as dt
import logging
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import select, text

from pw_core.db import transaction
from pw_core.llm.tracking import (
    _resolvers,
    clear_resolver_caches,
    llm_prompts,
    llm_runs,
    metadata,
    resolve_agent_type_id,
    resolve_llm_model_id,
    resolve_prompt_id,
)


@pytest.fixture(autouse=True)
def _clear_caches_between_tests():
    clear_resolver_caches()
    yield
    clear_resolver_caches()


@pytest.fixture()
def tracking_db(pw_engine):
    metadata.create_all(pw_engine)
    yield pw_engine
    metadata.drop_all(pw_engine)


# ---------------------------------------------------------------------------
# resolve_agent_type_id / resolve_llm_model_id (existing helpers — smoke)
# ---------------------------------------------------------------------------


def test_resolve_agent_type_id_inserts_and_caches(tracking_db):
    first = resolve_agent_type_id("drafter")
    second = resolve_agent_type_id("drafter")
    assert first == second
    assert isinstance(first, int) and first > 0


def test_resolve_llm_model_id_inserts_and_caches(tracking_db):
    first = resolve_llm_model_id("claude-opus-4-7")
    second = resolve_llm_model_id("claude-opus-4-7")
    assert first == second


# ---------------------------------------------------------------------------
# resolve_prompt_id — first-seen INSERT path
# ---------------------------------------------------------------------------


def test_first_call_inserts_and_returns_id(tracking_db):
    aid = resolve_agent_type_id("drafter")
    pid = resolve_prompt_id(
        agent_type_id=aid,
        part="system",
        version=1,
        content="drafter system prompt v1",
    )
    assert isinstance(pid, int) and pid > 0
    with transaction() as conn:
        row = conn.execute(
            text("SELECT content FROM llm_prompts WHERE id = :i"),
            {"i": pid},
        ).fetchone()
    assert row[0] == "drafter system prompt v1"


def test_empty_content_returns_none(tracking_db):
    aid = resolve_agent_type_id("drafter")
    assert resolve_prompt_id(agent_type_id=aid, part="system", version=1, content="") is None


def test_repeat_call_with_same_content_reuses_id(tracking_db):
    aid = resolve_agent_type_id("drafter")
    first = resolve_prompt_id(agent_type_id=aid, part="system", version=1, content="same text")
    second = resolve_prompt_id(agent_type_id=aid, part="system", version=1, content="same text")
    assert first == second


def test_bumped_version_gets_new_id(tracking_db):
    aid = resolve_agent_type_id("drafter")
    v1 = resolve_prompt_id(agent_type_id=aid, part="system", version=1, content="v1 text")
    v2 = resolve_prompt_id(agent_type_id=aid, part="system", version=2, content="v2 text")
    assert v1 != v2


def test_part_distinguishes_rows(tracking_db):
    """(agent, part, version) is the unique key — system and user at v1 are distinct."""
    aid = resolve_agent_type_id("drafter")
    sys_id = resolve_prompt_id(agent_type_id=aid, part="system", version=1, content="sys")
    usr_id = resolve_prompt_id(agent_type_id=aid, part="user", version=1, content="usr")
    assert sys_id != usr_id


def test_invalid_on_change_raises():
    with pytest.raises(ValueError, match="on_change must be"):
        resolve_prompt_id(
            agent_type_id=1,
            part="system",
            version=1,
            content="x",
            on_change="invalid_policy",
        )


# ---------------------------------------------------------------------------
# on_change = "keep_first" (default) — silently reuse existing text
# ---------------------------------------------------------------------------


class TestOnChangeKeepFirst:
    def test_differing_content_reuses_existing_row(self, tracking_db):
        aid = resolve_agent_type_id("drafter")
        first = resolve_prompt_id(
            agent_type_id=aid,
            part="system",
            version=1,
            content="original",
        )
        second = resolve_prompt_id(
            agent_type_id=aid,
            part="system",
            version=1,
            content="DIFFERENT",
            on_change="keep_first",
        )
        assert first == second
        # First-seen content is preserved.
        with transaction() as conn:
            row = conn.execute(
                text("SELECT content FROM llm_prompts WHERE id = :i"),
                {"i": first},
            ).fetchone()
        assert row[0] == "original"


# ---------------------------------------------------------------------------
# on_change = "error" — raise on mismatch
# ---------------------------------------------------------------------------


class TestOnChangeError:
    def test_matching_content_no_raise(self, tracking_db):
        aid = resolve_agent_type_id("drafter")
        first = resolve_prompt_id(
            agent_type_id=aid,
            part="system",
            version=1,
            content="x",
        )
        # Same text — fine, no raise.
        second = resolve_prompt_id(
            agent_type_id=aid,
            part="system",
            version=1,
            content="x",
            on_change="error",
        )
        assert first == second

    def test_differing_content_raises(self, tracking_db):
        aid = resolve_agent_type_id("drafter")
        resolve_prompt_id(
            agent_type_id=aid,
            part="system",
            version=1,
            content="original",
        )
        with pytest.raises(ValueError, match="bump the version"):
            resolve_prompt_id(
                agent_type_id=aid,
                part="system",
                version=1,
                content="DIFFERENT",
                on_change="error",
            )


# ---------------------------------------------------------------------------
# on_change = "update_unused" — mutate if not referenced, bump if referenced
# ---------------------------------------------------------------------------


class TestOnChangeUpdateUnused:
    def test_unused_row_updated_in_place(self, tracking_db):
        """No llm_runs row points at the prompt yet — text is safe to mutate."""
        aid = resolve_agent_type_id("drafter")
        first = resolve_prompt_id(
            agent_type_id=aid,
            part="system",
            version=1,
            content="original",
        )
        second = resolve_prompt_id(
            agent_type_id=aid,
            part="system",
            version=1,
            content="UPDATED",
            on_change="update_unused",
        )
        # Same row id, new content.
        assert first == second
        with transaction() as conn:
            row = conn.execute(
                text("SELECT content, version FROM llm_prompts WHERE id = :i"),
                {"i": first},
            ).fetchone()
        assert row[0] == "UPDATED"
        assert row[1] == 1  # version unchanged

    def test_referenced_row_bumps_version(self, tracking_db):
        """An llm_runs row cites the prompt → mutate-in-place would break audit →
        insert a new row at the next version."""
        aid = resolve_agent_type_id("drafter")
        from pw_core.llm.tracking import resolve_llm_model_id

        mid = resolve_llm_model_id("test-model")
        first = resolve_prompt_id(
            agent_type_id=aid,
            part="system",
            version=1,
            content="original",
        )
        # Create an llm_runs row that references the prompt.
        with transaction() as conn:
            conn.execute(
                text(
                    "INSERT INTO llm_runs "
                    "(agent_type_id, model_id, system_prompt_id, status) "
                    "VALUES (:a, :m, :p, 'success')"
                ),
                {"a": aid, "m": mid, "p": first},
            )
        # Now change the content — must bump, not mutate.
        second = resolve_prompt_id(
            agent_type_id=aid,
            part="system",
            version=1,
            content="REVISED",
            on_change="update_unused",
        )
        assert second != first
        with transaction() as conn:
            old = conn.execute(
                text("SELECT content, version FROM llm_prompts WHERE id = :i"),
                {"i": first},
            ).fetchone()
            new = conn.execute(
                text("SELECT content, version FROM llm_prompts WHERE id = :i"),
                {"i": second},
            ).fetchone()
        assert old[0] == "original"
        assert old[1] == 1
        assert new[0] == "REVISED"
        assert new[1] == 2  # MAX(version)+1 for this agent+part

    def test_matching_content_still_reuses(self, tracking_db):
        aid = resolve_agent_type_id("drafter")
        first = resolve_prompt_id(
            agent_type_id=aid,
            part="system",
            version=1,
            content="same",
            on_change="update_unused",
        )
        second = resolve_prompt_id(
            agent_type_id=aid,
            part="system",
            version=1,
            content="same",
            on_change="update_unused",
        )
        assert first == second


# ---------------------------------------------------------------------------
# One row per text under "update_unused"
# ---------------------------------------------------------------------------


def _seed(aid: int, version: int, content: str, *, part: str = "system") -> int:
    with transaction() as conn:
        result = conn.execute(
            llm_prompts.insert().values(
                agent_type_id=aid,
                part=part,
                version=version,
                content=content,
                effective_date=dt.date(2026, 1, 1),
            )
        )
        return int(result.inserted_primary_key[0])


def _cite(aid: int, prompt_id: int) -> None:
    """Record a run that references the prompt, so its text can no longer change in place."""
    mid = resolve_llm_model_id("test-model")
    with transaction() as conn:
        conn.execute(
            llm_runs.insert().values(
                agent_type_id=aid, model_id=mid, system_prompt_id=prompt_id, status="success"
            )
        )


def _rows(aid: int, *, part: str = "system") -> dict[int, tuple[int, str]]:
    """``{id: (version, content)}`` for one agent and part."""
    with transaction() as conn:
        rows = conn.execute(
            select(llm_prompts.c.id, llm_prompts.c.version, llm_prompts.c.content).where(
                llm_prompts.c.agent_type_id == aid, llm_prompts.c.part == part
            )
        ).fetchall()
    return {int(r[0]): (int(r[1]), r[2]) for r in rows}


def _resolve(aid: int, version: int, content: str, on_change: str = "update_unused") -> int | None:
    return resolve_prompt_id(
        agent_type_id=aid, part="system", version=version, content=content, on_change=on_change
    )


class TestOneRowPerText:
    def test_changed_text_at_a_referenced_version_adds_one_row(self, tracking_db):
        aid = resolve_agent_type_id("summarizer")
        first = _resolve(aid, 2, "text A")
        _cite(aid, first)

        ids = []
        for _ in range(5):
            ids.append(_resolve(aid, 2, "text B"))
            _cite(aid, ids[-1])

        assert len(set(ids)) == 1
        assert _rows(aid) == {first: (2, "text A"), ids[0]: (3, "text B")}

    def test_lowest_version_wins_when_several_rows_hold_the_text(self, tracking_db):
        aid = resolve_agent_type_id("summarizer")
        _cite(aid, _seed(aid, 2, "text A"))
        _seed(aid, 5, "text B")
        lowest = _seed(aid, 3, "text B")
        _seed(aid, 4, "text B")
        before = _rows(aid)

        assert _resolve(aid, 2, "text B") == lowest
        assert _rows(aid) == before

    def test_returning_text_gets_its_first_row(self, tracking_db):
        aid = resolve_agent_type_id("summarizer")
        first = _resolve(aid, 1, "text A")
        _cite(aid, first)
        second = _resolve(aid, 1, "text B")
        _cite(aid, second)

        assert _resolve(aid, 2, "text A") == first
        assert set(_rows(aid)) == {first, second}

    def test_version_bump_with_unchanged_text(self, tracking_db):
        aid = resolve_agent_type_id("summarizer")
        first = _resolve(aid, 1, "text A")

        assert _resolve(aid, 2, "text A") == first
        assert set(_rows(aid)) == {first}

        labelled = _resolve(aid, 2, "text A", "keep_first")
        assert labelled != first
        assert _rows(aid)[labelled] == (2, "text A")

    def test_unreferenced_row_is_left_alone_when_the_text_is_registered(self, tracking_db):
        aid = resolve_agent_type_id("summarizer")
        registered = _seed(aid, 1, "text A")
        _seed(aid, 2, "text B")
        before = _rows(aid)

        assert _resolve(aid, 2, "text A") == registered
        assert _rows(aid) == before

    def test_texts_differing_only_in_case_are_two_texts(self, tracking_db):
        aid = resolve_agent_type_id("summarizer")
        _cite(aid, _seed(aid, 1, "text a"))

        pid = _resolve(aid, 1, "Text A")

        assert _rows(aid)[pid] == (2, "Text A")

    def test_another_agents_or_parts_text_is_not_reused(self, tracking_db):
        aid = resolve_agent_type_id("summarizer")
        other = resolve_agent_type_id("reviewer")
        _seed(other, 1, "text A")
        _seed(aid, 1, "text A", part="user")

        pid = _resolve(aid, 1, "text A")

        assert _rows(aid) == {pid: (1, "text A")}

    def test_keep_first_returns_the_labelled_row_below_the_highest_version(self, tracking_db):
        aid = resolve_agent_type_id("summarizer")
        labelled = _seed(aid, 2, "text A")
        _seed(aid, 7, "text B")
        before = _rows(aid)

        assert _resolve(aid, 2, "text B", "keep_first") == labelled
        assert _rows(aid) == before


class TestErrorMessage:
    def test_names_the_version_that_holds_the_text(self, tracking_db):
        aid = resolve_agent_type_id("summarizer")
        _seed(aid, 1, "text A")
        _seed(aid, 4, "text B")
        _seed(aid, 6, "text B")

        with pytest.raises(ValueError, match="bump the version.*already registered as version 4"):
            _resolve(aid, 1, "text B", "error")

    def test_names_the_next_free_version_for_new_text(self, tracking_db):
        aid = resolve_agent_type_id("summarizer")
        _seed(aid, 1, "text A")
        _seed(aid, 4, "text B")

        with pytest.raises(ValueError, match="bump the version.*next free version is 5"):
            _resolve(aid, 1, "text C", "error")


# ---------------------------------------------------------------------------
# Concurrent callers — pw_engine hands each thread its own connection (NullPool
# over a file or server database)
# ---------------------------------------------------------------------------

_THREADS = 8


def _race(call: Callable[[int], int | None]) -> list[int | None]:
    """Run ``call(0..7)`` on eight threads released together; results in index order."""
    barrier = threading.Barrier(_THREADS)

    def worker(i: int) -> int | None:
        barrier.wait(timeout=30)
        return call(i)

    with ThreadPoolExecutor(max_workers=_THREADS) as pool:
        return list(pool.map(worker, range(_THREADS)))


class TestConcurrentCallers:
    def test_threads_hold_separate_connections(self, tracking_db):
        """The races below prove nothing on a shared connection."""
        barrier = threading.Barrier(_THREADS)

        def connection_identity(_: int) -> int:
            with transaction() as conn:
                barrier.wait(timeout=30)
                return id(conn.connection.dbapi_connection)

        with ThreadPoolExecutor(max_workers=_THREADS) as pool:
            seen = list(pool.map(connection_identity, range(_THREADS)))
        assert len(set(seen)) == _THREADS

    def test_same_new_text_at_a_referenced_version(self, tracking_db):
        aid = resolve_agent_type_id("summarizer")
        first = _seed(aid, 2, "text A")
        _cite(aid, first)

        ids = _race(lambda _: _resolve(aid, 2, "text B"))

        assert None not in ids
        assert len(set(ids)) == 1
        assert _rows(aid) == {first: (2, "text A"), ids[0]: (3, "text B")}

    def test_first_registration_under_keep_first(self, tracking_db):
        aid = resolve_agent_type_id("summarizer")
        for version in (1, 2, 3):
            ids = _race(lambda _, v=version: _resolve(aid, v, f"text {v}", "keep_first"))
            assert None not in ids
            assert len(set(ids)) == 1
        assert sorted(_rows(aid).values()) == [(1, "text 1"), (2, "text 2"), (3, "text 3")]

    def test_two_new_texts_each_get_their_own_row(self, tracking_db):
        aid = resolve_agent_type_id("summarizer")
        _cite(aid, _seed(aid, 2, "text A"))

        ids = _race(lambda i: _resolve(aid, 2, f"new text {i % 2}"))

        rows = _rows(aid)
        assert [rows[pid][1] for pid in ids] == [f"new text {i % 2}" for i in range(_THREADS)]
        assert len(rows) == 3

    def test_a_caller_that_loses_the_insert_to_another_process(self, tracking_db, monkeypatch):
        """Across processes the lock does not help: the insert is ignored and the winner's row
        is read back in a later transaction."""
        aid = resolve_agent_type_id("summarizer")
        winner: list[int] = []
        real_insert = _resolvers._insert_prompt

        def insert_after_winner(conn, prompt):
            if not winner:
                with ThreadPoolExecutor(max_workers=1) as pool:
                    winner.append(pool.submit(_seed, aid, 1, "text A").result(timeout=30))
            real_insert(conn, prompt)

        monkeypatch.setattr(_resolvers, "_insert_prompt", insert_after_winner)

        assert _resolve(aid, 1, "text A", "keep_first") == winner[0]


def test_gives_up_with_a_warning_when_the_row_never_appears(tracking_db, monkeypatch, caplog):
    aid = resolve_agent_type_id("summarizer")
    attempts: list[int] = []
    monkeypatch.setattr(_resolvers, "_insert_prompt", lambda conn, prompt: attempts.append(1))
    with caplog.at_level(logging.WARNING, logger=_resolvers.__name__):
        assert _resolve(aid, 1, "text A", "keep_first") is None
    assert len(attempts) == 3
    assert sum("prompt_id_unresolved" in r.getMessage() for r in caplog.records) == 1
