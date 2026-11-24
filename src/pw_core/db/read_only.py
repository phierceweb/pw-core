"""A connection the database refuses to write on. See ``docs/database.md``."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import event
from sqlalchemy.engine import Connection

from pw_core.db.connection import get_engine
from pw_core.db.dialect import _dialect_name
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
    """
    engine = get_engine(url)
    if not event.contains(engine, "checkin", _switch_back):
        event.listen(engine, "checkin", _switch_back)
    with engine.connect() as conn:
        state, on, off = _SWITCH[_dialect_name(conn)]
        if str(conn.exec_driver_sql(state).scalar()).lower() not in ("on", "1"):
            pooled = conn.connection
            if pooled.record_info is not None:  # typed Optional; None only once detached
                pooled.record_info[_MARKER] = (pooled.dbapi_connection, off)
            conn.exec_driver_sql(on)
        conn.commit()
        yield conn
