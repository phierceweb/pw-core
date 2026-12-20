"""pw_core.db.read_only_transaction: the database refuses writes for the block, on every dialect."""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine, event, pool, text
from sqlalchemy.exc import DBAPIError

import pw_core.db as db
import pw_core.db.connection as conn_mod
from pw_core.db import read_only_transaction, transaction
from pw_foundation.exceptions import DataError


@pytest.fixture()
def notes(pw_engine, monkeypatch):
    """A one-row table on an engine with a single pooled connection, so the block after a
    read-only one is handed the very connection it used."""
    engine = create_engine(pw_engine.url, poolclass=pool.QueuePool, pool_size=1, max_overflow=0)
    monkeypatch.setattr(conn_mod, "_engine", engine)
    with transaction() as conn:
        conn.execute(text("CREATE TABLE ro_notes (id INTEGER PRIMARY KEY, body VARCHAR(20))"))
        conn.execute(text("INSERT INTO ro_notes VALUES (1, 'kept')"))
    yield engine
    engine.dispose()


def _bodies() -> list[str]:
    with transaction() as conn:
        return [r[0] for r in conn.execute(text("SELECT body FROM ro_notes ORDER BY id"))]


def test_is_exported_from_pw_core_db():
    assert "read_only_transaction" in db.__all__


def test_reads_are_served(notes):
    with read_only_transaction() as conn:
        assert conn.execute(text("SELECT body FROM ro_notes")).scalar() == "kept"


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO ro_notes VALUES (2, 'new')",
        "UPDATE ro_notes SET body = 'changed'",
        "DELETE FROM ro_notes",
        "CREATE TABLE ro_other (id INTEGER PRIMARY KEY)",
        "DROP TABLE ro_notes",
        "WITH gone AS (SELECT 1 AS id) DELETE FROM ro_notes WHERE id IN (SELECT id FROM gone)",
    ],
)
def test_a_write_is_refused_by_the_database(notes, statement):
    with pytest.raises(DBAPIError), read_only_transaction() as conn:
        conn.execute(text(statement))
    assert _bodies() == ["kept"]
    with transaction() as conn:
        assert conn.execute(text("SELECT count(*) FROM ro_notes")).scalar() == 1


def test_a_commit_inside_the_block_does_not_reopen_writes(notes):
    with pytest.raises(DBAPIError), read_only_transaction() as conn:
        conn.execute(text("SELECT 1"))
        conn.commit()
        conn.execute(text("INSERT INTO ro_notes VALUES (2, 'new')"))
    assert _bodies() == ["kept"]


def test_a_commit_smuggled_ahead_of_a_write_is_refused_on_postgres(notes):
    if notes.dialect.name != "postgresql":
        pytest.skip("only psycopg sends several statements in one string")
    with pytest.raises(DBAPIError), read_only_transaction() as conn:
        conn.execute(text("COMMIT; INSERT INTO ro_notes VALUES (2, 'new')"))
    assert _bodies() == ["kept"]


def test_writes_work_again_after_the_block(notes):
    with read_only_transaction() as conn:
        conn.execute(text("SELECT 1"))
    with transaction() as conn:
        conn.execute(text("INSERT INTO ro_notes VALUES (2, 'after')"))
    assert _bodies() == ["kept", "after"]


def test_writes_work_again_after_the_block_raises(notes):
    with pytest.raises(LookupError), read_only_transaction() as conn:
        conn.execute(text("SELECT 1"))
        raise LookupError("caller's own failure")
    with transaction() as conn:
        conn.execute(text("INSERT INTO ro_notes VALUES (2, 'after')"))
    assert _bodies() == ["kept", "after"]


def test_closing_the_connection_inside_the_block_leaves_the_pool_writable(notes):
    with read_only_transaction() as conn:
        conn.close()
    with transaction() as conn:
        conn.execute(text("INSERT INTO ro_notes VALUES (2, 'after')"))
    assert _bodies() == ["kept", "after"]


def test_a_failure_while_switching_on_leaves_the_pool_writable(notes):
    def _fail_the_commit(conn):
        raise RuntimeError("commit failed")

    event.listen(notes, "commit", _fail_the_commit)
    try:
        with pytest.raises(RuntimeError, match="commit failed"), read_only_transaction():
            pass
    finally:
        event.remove(notes, "commit", _fail_the_commit)
    with transaction() as conn:
        conn.execute(text("INSERT INTO ro_notes VALUES (2, 'after')"))
    assert _bodies() == ["kept", "after"]


def test_clearing_the_connection_info_does_not_skip_the_switch_back(notes):
    with read_only_transaction() as conn:
        conn.info.clear()
    with transaction() as conn:
        conn.execute(text("INSERT INTO ro_notes VALUES (2, 'after')"))
    assert _bodies() == ["kept", "after"]


def test_a_session_that_was_already_read_only_is_left_read_only(notes):
    from pw_core.db import read_only

    make_read_only = read_only._SWITCH[notes.dialect.name][1]
    with notes.connect() as conn:
        conn.exec_driver_sql(make_read_only)
        conn.commit()
    with read_only_transaction() as conn:
        assert conn.execute(text("SELECT body FROM ro_notes")).scalar() == "kept"
        with pytest.raises(DBAPIError):
            conn.execute(text("INSERT INTO ro_notes VALUES (2, 'inside')"))
    with pytest.raises(DBAPIError), notes.connect() as conn:
        conn.execute(text("INSERT INTO ro_notes VALUES (2, 'after')"))


def test_a_read_only_transaction_is_not_taken_for_a_read_only_session(notes, monkeypatch):
    """``transaction_read_only`` is on here; only ``default_transaction_read_only`` says that the
    session would write again after a commit."""
    if notes.dialect.name != "postgresql":
        pytest.skip("only Postgres reports the transaction and the session apart")
    reader = notes.execution_options(postgresql_readonly=True)
    monkeypatch.setattr(conn_mod, "_engine", reader)
    with read_only_transaction() as conn, pytest.raises(DBAPIError):
        conn.execute(text("COMMIT; INSERT INTO ro_notes VALUES (2, 'new')"))
    monkeypatch.setattr(conn_mod, "_engine", notes)
    assert _bodies() == ["kept"]


@pytest.mark.parametrize("answer", ["'maybe'", "2", "''", "NULL"])
def test_an_unrecognised_state_raises_before_switching(notes, monkeypatch, answer):
    from pw_core.db import read_only

    _state, on, off = read_only._SWITCH[notes.dialect.name]
    monkeypatch.setitem(read_only._SWITCH, notes.dialect.name, (f"SELECT {answer}", on, off))
    entered = []
    with pytest.raises(DataError):
        with read_only_transaction():
            entered.append(True)
    assert entered == []
    with transaction() as conn:
        conn.execute(text("INSERT INTO ro_notes VALUES (2, 'after')"))
    assert _bodies() == ["kept", "after"]


def test_a_connection_that_would_not_be_switched_back_raises(notes):
    from pw_core.db import read_only

    def _detach(conn):
        conn.detach()

    def _record(conn, cursor, statement, *args):
        ran.append(statement)

    state, _on, _off = read_only._SWITCH[notes.dialect.name]
    entered, ran = [], []
    event.listen(notes, "engine_connect", _detach)
    event.listen(notes, "before_cursor_execute", _record)
    try:
        with pytest.raises(DataError):
            with read_only_transaction():
                entered.append(True)
    finally:
        event.remove(notes, "engine_connect", _detach)
        event.remove(notes, "before_cursor_execute", _record)
    assert entered == []
    assert ran == [state]


def test_a_server_that_cannot_report_its_state_raises_before_switching(notes, monkeypatch):
    from pw_core.db import read_only

    _state, on, off = read_only._SWITCH[notes.dialect.name]
    monkeypatch.setitem(
        read_only._SWITCH, notes.dialect.name, ("SELECT no_such_setting_fn()", on, off)
    )
    entered = []
    with pytest.raises(DBAPIError):
        with read_only_transaction():
            entered.append(True)
    assert entered == []
    with transaction() as conn:
        conn.execute(text("INSERT INTO ro_notes VALUES (2, 'after')"))
    assert _bodies() == ["kept", "after"]


def test_a_spent_marker_does_not_switch_a_later_read_only_session(notes):
    from pw_core.db import read_only

    make_read_only = read_only._SWITCH[notes.dialect.name][1]
    with read_only_transaction() as conn:
        conn.execute(text("SELECT 1"))
    with notes.connect() as conn:
        conn.exec_driver_sql(make_read_only)
        conn.commit()
    with read_only_transaction() as conn:
        conn.execute(text("SELECT 1"))
    with pytest.raises(DBAPIError), notes.connect() as conn:
        conn.execute(text("INSERT INTO ro_notes VALUES (2, 'after')"))


def test_a_marker_left_by_a_detached_connection_does_not_switch_another_session(notes):
    from pw_core.db import read_only

    make_read_only = read_only._SWITCH[notes.dialect.name][1]
    with read_only_transaction() as conn:
        conn.detach()

    def _read_only_sessions(dbapi_conn, record):
        cursor = dbapi_conn.cursor()
        cursor.execute(make_read_only)
        cursor.close()
        dbapi_conn.commit()

    event.listen(notes, "connect", _read_only_sessions)
    try:
        with notes.connect() as conn:
            conn.execute(text("SELECT 1"))
        with pytest.raises(DBAPIError), notes.connect() as conn:
            conn.execute(text("INSERT INTO ro_notes VALUES (2, 'after')"))
    finally:
        event.remove(notes, "connect", _read_only_sessions)


def test_a_connection_that_cannot_be_switched_back_is_discarded(notes, monkeypatch):
    from pw_core.db import read_only

    state, on, _off = read_only._SWITCH[notes.dialect.name]
    monkeypatch.setitem(read_only._SWITCH, notes.dialect.name, (state, on, "NOT A STATEMENT"))
    with read_only_transaction() as conn:
        conn.execute(text("SELECT 1"))
    with transaction() as conn:
        conn.execute(text("INSERT INTO ro_notes VALUES (2, 'after')"))
    assert _bodies() == ["kept", "after"]


@pytest.fixture()
def shared_memory_db(monkeypatch):
    """An in-memory SQLite engine: one connection shared by every borrower, gone if it closes."""
    engine = create_engine(
        "sqlite://", poolclass=pool.StaticPool, connect_args={"check_same_thread": False}
    )
    monkeypatch.setattr(conn_mod, "_engine", engine)
    with transaction() as conn:
        conn.execute(text("CREATE TABLE ro_notes (id INTEGER PRIMARY KEY, body VARCHAR(20))"))
        conn.execute(text("INSERT INTO ro_notes VALUES (1, 'kept')"))
    yield engine
    engine.dispose()


def _reads(conn):
    conn.execute(text("SELECT 1"))


def _closes(conn):
    conn.close()


def _raises(conn):
    raise LookupError("caller's own failure")


@pytest.mark.parametrize("body", [_reads, _closes, _raises])
def test_a_shared_in_memory_database_survives_the_block(shared_memory_db, body):
    try:
        with read_only_transaction() as conn:
            body(conn)
    except LookupError:
        pass
    with transaction() as conn:
        conn.execute(text("INSERT INTO ro_notes VALUES (2, 'after')"))
    assert _bodies() == ["kept", "after"]
