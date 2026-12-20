"""A connection the database refuses to write on. See ``docs/database.md``."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import event
from sqlalchemy.engine import Connection

from pw_core.db.connection import get_engine
from pw_core.db.dialect import _dialect_name
from pw_foundation.exceptions import DataError
from pw_foundation.log import get_logger

__all__ = ["read_only_transaction"]

# Session-scoped on purpose: a transaction-scoped switch ends with the transaction, so MySQL's
# implicit commit before DDL and a statement string that commits first would both write.
_SWITCH = {
    "postgresql": (
        "SHOW default_transaction_read_only",
        "SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY",
        "SET SESSION CHARACTERISTICS AS TRANSACTION READ WRITE",
    ),
    "mysql": (
        "SELECT @@session.transaction_read_only",
        "SET SESSION TRANSACTION READ ONLY",
        "SET SESSION TRANSACTION READ WRITE",
    ),
    "sqlite": ("PRAGMA query_only", "PRAGMA query_only = ON", "PRAGMA query_only = OFF"),
}
_MARKER = "pw_core.read_only"


def _switch_back(dbapi_conn: Any, record: Any) -> None:
    """Pool check-in: undo the switch before the connection can be borrowed again."""
    switched, off = record.record_info.pop(_MARKER, (None, None))
    if switched is None or switched is not dbapi_conn:
        return
    try:
        cursor = dbapi_conn.cursor()
        cursor.execute(off)
        cursor.close()
        dbapi_conn.commit()
    except Exception as exc:
        get_logger(__name__).warning("read_only_switch_back_failed", statement=off, error=str(exc))
        record.invalidate()


@contextmanager
def read_only_transaction(url: str | None = None) -> Iterator[Connection]:
    """Yield a pooled connection on which the database refuses writes for the whole block.

    A refused statement raises SQLAlchemy's ``DBAPIError``; ``docs/database.md`` has the limits.

    Raises:
        DataError: The connection could not be made read-only and switched back afterwards.
    """
    engine = get_engine(url)
    if not event.contains(engine, "checkin", _switch_back):
        event.listen(engine, "checkin", _switch_back)
    with engine.connect() as conn:
        dialect = _dialect_name(conn)
        state, on, off = _SWITCH[dialect]
        answer = conn.exec_driver_sql(state).scalar()
        current = str(answer).lower()
        if current not in ("on", "1"):
            if current not in ("off", "0"):
                raise DataError(
                    "cannot tell whether the session is read-only",
                    context={"dialect": dialect, "statement": state, "answer": answer},
                )
            pooled = conn.connection
            if pooled.record_info is None:
                raise DataError(
                    "a connection detached from its pool would not be switched back",
                    context={"dialect": dialect},
                )
            pooled.record_info[_MARKER] = (pooled.dbapi_connection, off)
            conn.exec_driver_sql(on)
        conn.commit()
        yield conn
