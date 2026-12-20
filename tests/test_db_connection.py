"""Tests for pw_core.db.connection — database connection management."""

from __future__ import annotations

import inspect
import logging
import socket
import sqlite3
import subprocess
import sys
import threading
import types

import pytest
from sqlalchemy import create_engine, make_url, text
from sqlalchemy.exc import DatabaseError, OperationalError

import pw_core.db.connection as conn_mod
from pw_core.db.connection import (
    DatabaseUnavailableError,
    _install_mysqldb_shim,
    connect_args,
    db_url,
    get_engine,
    is_sqlite,
    ping,
    reset_engine,
    transaction,
)
from pw_core.testing import _server_db
from pw_foundation.exceptions import ConfigurationError


class TestDbUrl:
    def test_from_env(self, monkeypatch):
        monkeypatch.setenv("DATABASE_URL", "sqlite:///test.db")
        assert db_url() == "sqlite:///test.db"

    def test_strips_whitespace(self, monkeypatch):
        monkeypatch.setenv("DATABASE_URL", "  sqlite:///test.db  ")
        assert db_url() == "sqlite:///test.db"

    def test_fallback_sqlite(self, monkeypatch):
        monkeypatch.delenv("DATABASE_URL", raising=False)
        result = db_url(fallback_sqlite="data.db")
        assert result.startswith("sqlite:///")
        assert "data.db" in result

    def test_raises_when_no_url_no_fallback(self, monkeypatch):
        monkeypatch.delenv("DATABASE_URL", raising=False)
        with pytest.raises(DatabaseUnavailableError, match="DATABASE_URL is not set"):
            db_url()

    def test_custom_env_var(self, monkeypatch):
        monkeypatch.setenv("MY_DB", "sqlite:///custom.db")
        assert db_url(env_var="MY_DB") == "sqlite:///custom.db"

    def test_is_configuration_error(self):
        assert issubclass(DatabaseUnavailableError, ConfigurationError)

    def test_env_var_wins_over_fallback(self, monkeypatch):
        monkeypatch.setenv("DATABASE_URL", "mysql://real")
        result = db_url(fallback_sqlite="fallback.db")
        assert result == "mysql://real"


class TestIsSqlite:
    def test_sqlite_url(self, monkeypatch):
        monkeypatch.setenv("DATABASE_URL", "sqlite:///test.db")
        assert is_sqlite("sqlite:///test.db") is True

    def test_mysql_url(self, monkeypatch):
        monkeypatch.setenv("DATABASE_URL", "mysql://localhost/db")
        assert is_sqlite("mysql://localhost/db") is False


class TestIsPostgres:
    def test_postgresql_url(self):
        from pw_core.db.connection import is_postgres

        assert is_postgres("postgresql+psycopg://localhost/db") is True
        assert is_postgres("postgres://localhost/db") is True

    def test_non_postgres_urls(self):
        from pw_core.db.connection import is_postgres

        assert is_postgres("sqlite:///x.db") is False
        assert is_postgres("mysql://localhost/db") is False


class TestDialectOf:
    def test_sqlite(self):
        from pw_core.db.connection import dialect_of

        assert dialect_of("sqlite:///x.db") == "sqlite"

    def test_mysql(self):
        from pw_core.db.connection import dialect_of

        assert dialect_of("mysql://localhost/db") == "mysql"
        assert dialect_of("mariadb://localhost/db") == "mysql"

    def test_postgresql(self):
        from pw_core.db.connection import dialect_of

        assert dialect_of("postgresql+psycopg://localhost/db") == "postgresql"
        assert dialect_of("postgres://localhost/db") == "postgresql"

    def test_unknown_raises(self):
        from pw_core.db.connection import dialect_of
        from pw_foundation.exceptions import ConfigurationError

        with pytest.raises(ConfigurationError):
            dialect_of("oracle://localhost/db")


class TestPostgresEngine:
    """Engine instantiation only — no real connection. Skipped when psycopg
    is not installed."""

    def test_engine_has_postgresql_dialect(self):
        psycopg = pytest.importorskip("psycopg")  # noqa: F841

        from pw_core.db.connection import get_engine, reset_engine

        reset_engine()
        try:
            engine = get_engine("postgresql+psycopg://demo:demo@127.0.0.1:5432/nope")
            assert engine.dialect.name == "postgresql"
        finally:
            reset_engine()


class TestPublicReExports:
    def test_is_postgres_re_exported(self):
        from pw_core.db import is_postgres as exported
        from pw_core.db.connection import is_postgres

        assert exported is is_postgres

    def test_dialect_of_re_exported(self):
        from pw_core.db import dialect_of as exported
        from pw_core.db.connection import dialect_of

        assert exported is dialect_of


class TestGetEngine:
    def test_returns_engine(self, pw_engine):
        engine = get_engine()
        assert engine is not None

    def test_caches_engine(self, pw_engine):
        assert get_engine() is get_engine()


class TestGetEngineConcurrency:
    """Two threads racing an uncached get_engine must build exactly one engine."""

    def test_single_engine_built_under_a_race(self, monkeypatch, tmp_path):
        import pw_core.db.connection as conn_mod

        real_create = conn_mod.create_engine
        created: list = []
        # Both threads meet here only if both got past the cache check; the
        # timeout is what lets the serialized path through alone.
        gate = threading.Barrier(2)

        def gated_create(*args, **kwargs):
            engine = real_create(*args, **kwargs)
            created.append(engine)
            try:
                gate.wait(timeout=0.5)
            except threading.BrokenBarrierError:
                pass
            return engine

        monkeypatch.setattr(conn_mod, "create_engine", gated_create)
        url = f"sqlite:///{tmp_path / 'race.db'}"
        got: list = []
        reset_engine()
        try:
            threads = [
                threading.Thread(target=lambda: got.append(get_engine(url))) for _ in range(2)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)
            assert len(created) == 1, "raced get_engine built a second, orphaned engine"
            assert got == [created[0], created[0]]
            assert conn_mod._engine is created[0]
        finally:
            reset_engine()


class TestGetEngineUrlMismatchWarning:
    def test_differing_url_warns_and_returns_cached(self, pw_engine, caplog):
        with caplog.at_level(logging.WARNING, logger="pw_core.db.connection"):
            engine = get_engine("mysql://alice:s3cr3t@db.example.test:3306/other")
        assert engine is pw_engine
        messages = [r.getMessage() for r in caplog.records]
        assert any("get_engine_url_ignored" in m for m in messages)
        joined = " ".join(messages)
        assert "s3cr3t" not in joined
        assert "alice" not in joined
        assert "db.example.test" in joined

    def test_matching_url_no_warning(self, pw_engine, caplog):
        url = pw_engine.url.render_as_string(hide_password=False)
        with caplog.at_level(logging.WARNING, logger="pw_core.db.connection"):
            engine = get_engine(url)
        assert engine is pw_engine
        assert not [r for r in caplog.records if "get_engine_url_ignored" in r.getMessage()]

    def test_none_url_no_warning(self, pw_engine, caplog):
        with caplog.at_level(logging.WARNING, logger="pw_core.db.connection"):
            engine = get_engine()
        assert engine is pw_engine
        assert not [r for r in caplog.records if "get_engine_url_ignored" in r.getMessage()]


class TestMysqldbShim:
    """The PyMySQL install_as_MySQLdb shim must be an engine-creation concern,
    never an import side effect. Import-state assertions run in a subprocess
    because this process's sys.modules is already polluted."""

    def _run(self, code: str) -> None:
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr

    def test_import_pf_core_db_does_not_install_shim(self):
        self._run(
            "import sys, pw_core.db; "
            "assert 'MySQLdb' not in sys.modules, 'shim installed at import time'"
        )

    def test_bare_mysql_url_engine_installs_shim(self):
        pytest.importorskip("pymysql")
        self._run(
            "import sys; "
            "from pw_core.db.connection import get_engine; "
            "engine = get_engine('mysql://demo:demo@127.0.0.1:3306/nope'); "
            "import pymysql; "
            "assert sys.modules.get('MySQLdb') is pymysql; "
            "assert engine.dialect.name == 'mysql'"
        )

    def test_explicit_pymysql_driver_skips_shim(self):
        pytest.importorskip("pymysql")
        self._run(
            "import sys; "
            "from pw_core.db.connection import get_engine; "
            "engine = get_engine('mysql+pymysql://demo:demo@127.0.0.1:3306/nope'); "
            "assert 'MySQLdb' not in sys.modules; "
            "assert engine.dialect.driver == 'pymysql'"
        )

    def test_shim_scheme_matrix(self, monkeypatch):
        calls: list[bool] = []
        fake = types.ModuleType("pymysql")
        fake.install_as_MySQLdb = lambda: calls.append(True)
        monkeypatch.setitem(sys.modules, "pymysql", fake)
        _install_mysqldb_shim("mysql://u:p@h/db")
        _install_mysqldb_shim("mariadb://u:p@h/db")
        assert len(calls) == 2
        _install_mysqldb_shim("mysql+pymysql://u:p@h/db")
        _install_mysqldb_shim("sqlite:///x.db")
        _install_mysqldb_shim("postgresql+psycopg://h/db")
        assert len(calls) == 2

    def test_shim_missing_pymysql_is_noop(self, monkeypatch):
        # None in sys.modules makes `import pymysql` raise ModuleNotFoundError.
        monkeypatch.setitem(sys.modules, "pymysql", None)
        monkeypatch.delitem(sys.modules, "MySQLdb", raising=False)
        _install_mysqldb_shim("mysql://u:p@h/db")  # must not raise
        assert "MySQLdb" not in sys.modules


class TestResetEngine:
    def test_clears_the_cached_engine(self, pw_engine):
        import pw_core.db.connection as conn_mod

        get_engine()
        assert conn_mod._engine is not None
        reset_engine()
        assert conn_mod._engine is None


class TestTransaction:
    @staticmethod
    def _count(name: str) -> int:
        # Read back through a NEW transaction: pw_connection holds its own open
        # one, so a commit here is not reliably visible on it.
        with transaction() as conn:
            return conn.execute(
                text("SELECT COUNT(*) FROM items WHERE name = :name"), {"name": name}
            ).scalar()

    def test_commits_on_success(self, pw_tables, pw_connection):
        with transaction() as conn:
            conn.execute(text("INSERT INTO items (name) VALUES (:name)"), {"name": "tx_commit"})
        assert self._count("tx_commit") == 1

    def test_rolls_back_on_exception(self, pw_tables, pw_connection):
        with pytest.raises(RuntimeError, match="boom"):
            with transaction() as conn:
                conn.execute(
                    text("INSERT INTO items (name) VALUES (:name)"), {"name": "tx_rollback"}
                )
                raise RuntimeError("boom")
        assert self._count("tx_rollback") == 0

    def test_yields_connection(self, pw_tables, pw_connection):
        with transaction() as conn:
            result = conn.execute(text("SELECT 1")).scalar()
            assert result == 1


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class TestPing:
    def test_ping_executes_a_query(self, pw_engine):
        from sqlalchemy import event

        seen: list[str] = []

        def _spy(conn, cursor, statement, *args):
            seen.append(statement)

        event.listen(pw_engine, "before_cursor_execute", _spy)
        try:
            ping()
        finally:
            event.remove(pw_engine, "before_cursor_execute", _spy)
        assert any("SELECT 1" in s for s in seen)

    @pytest.fixture
    def no_cached_engine(self):
        reset_engine()
        yield
        reset_engine()

    def test_reachable_database_passes(self, no_cached_engine, tmp_path):
        ping(f"sqlite:///{tmp_path / 'up.db'}")

    def test_unopenable_database_is_unavailable(self, no_cached_engine, tmp_path):
        # The path is a directory, so sqlite3 cannot open it as the database file.
        with pytest.raises(DatabaseUnavailableError, match="unable to open database file") as exc:
            ping(f"sqlite:///{tmp_path}")
        assert isinstance(exc.value.__cause__, OperationalError)

    def test_run_cli_prints_the_error_and_exits_1(self, no_cached_engine, tmp_path, capsys):
        pytest.importorskip("typer")
        from pw_core.cli import create_cli, run_cli

        app = create_cli("test")

        @app.command()
        def check() -> None:
            ping(f"sqlite:///{tmp_path}")

        with pytest.raises(SystemExit) as exc:
            run_cli(app, args=["check"])
        captured = capsys.readouterr()
        printed = " ".join((captured.out + captured.err).split())
        assert exc.value.code == 1
        assert "unable to open database file" in printed

    def test_refused_server_is_unavailable(self, no_cached_engine):
        pytest.importorskip("pymysql")
        with pytest.raises(DatabaseUnavailableError, match="Can't connect to MySQL server") as exc:
            ping(f"mysql+pymysql://demo:demo@127.0.0.1:{_closed_port()}/nope")
        assert isinstance(exc.value.__cause__, OperationalError)

    def test_failure_on_the_probe_query_is_unavailable(self, no_cached_engine, tmp_path):
        from sqlalchemy import event

        engine = get_engine(f"sqlite:///{tmp_path / 'up.db'}")

        # Where a pooled connection to a since-stopped server fails: after checkout.
        @event.listens_for(engine, "do_execute")
        def _fail(cursor, statement, parameters, context):
            raise sqlite3.OperationalError("disk I/O error")

        with pytest.raises(DatabaseUnavailableError, match="disk I/O error") as exc:
            ping()
        assert isinstance(exc.value.__cause__, OperationalError)

    def test_password_is_masked_in_the_message(self, monkeypatch):
        import pw_core.db.connection as conn_mod
        from sqlalchemy.engine import make_url

        class _RejectingEngine:
            url = make_url("postgresql://demo:s3cret-pw@db.invalid/app")

            def connect(self):
                raise OperationalError("SELECT 1", {}, Exception('password "s3cret-pw" rejected'))

        monkeypatch.setattr(conn_mod, "get_engine", lambda url=None: _RejectingEngine())
        with pytest.raises(DatabaseUnavailableError, match='password "\\*\\*\\*" rejected') as exc:
            ping()
        assert "s3cret-pw" not in str(exc.value)

    @pytest.mark.parametrize(
        ("password", "driver_text", "shown"),
        [
            (
                "o",
                "Access denied for user 'bob'@'localhost' (using password: YES)",
                "Access denied for user 'bob'@'localhost' (using password: YES)",
            ),
            ("o", 'password "o" rejected', 'password "***" rejected'),
            (
                "pw",
                "dsn user:pw@db.invalid refused; pwned, xpw",
                "dsn user:***@db.invalid refused; pwned, xpw",
            ),
            ("a.b", "auth a.b failed for aXb", "auth *** failed for aXb"),
        ],
    )
    def test_a_short_password_is_masked_only_where_it_stands_alone(
        self, monkeypatch, password, driver_text, shown
    ):
        import pw_core.db.connection as conn_mod
        from sqlalchemy.engine import URL

        class _RejectingEngine:
            url = URL.create("postgresql", "demo", password, "db.invalid", database="app")

            def connect(self):
                raise OperationalError("SELECT 1", {}, Exception(driver_text))

        monkeypatch.setattr(conn_mod, "get_engine", lambda url=None: _RejectingEngine())
        with pytest.raises(DatabaseUnavailableError) as exc:
            ping()
        assert str(exc.value) == f"cannot connect to the database: {shown}"

    def test_non_operational_errors_propagate_unchanged(self, no_cached_engine, tmp_path):
        not_a_db = tmp_path / "notes.txt"
        not_a_db.write_text("x" * 4096)
        with pytest.raises(DatabaseError, match="file is not a database"):
            ping(f"sqlite:///{not_a_db}")


def _engine_kwargs(monkeypatch, url: str) -> dict:
    """Kwargs ``get_engine`` hands to ``create_engine`` for ``url``."""
    import pw_core.db.connection as conn_mod

    real_create = conn_mod.create_engine
    captured: dict = {}

    def spy(url_arg, **kwargs):
        captured.update(kwargs)
        return real_create(url_arg, **kwargs)

    monkeypatch.setattr(conn_mod, "create_engine", spy)
    reset_engine()
    try:
        get_engine(url)
    finally:
        reset_engine()
    return captured


class TestConnectTimeout:
    """An unbounded connect leaves the caller hanging until the OS gives up."""

    @pytest.fixture(autouse=True)
    def _clear_env(self, monkeypatch):
        monkeypatch.delenv("DB_CONNECT_TIMEOUT_S", raising=False)

    def test_sqlite_has_no_socket_to_bound(self):
        assert connect_args("sqlite:///data.db") == {}

    def test_postgres_bounded_by_default(self):
        assert connect_args("postgresql+psycopg://h/db") == {"connect_timeout": 10}

    def test_mysql_default_driver_bounded(self):
        assert connect_args("mysql://h/db") == {"connect_timeout": 10}
        assert connect_args("MariaDB+PyMySQL://h/db?charset=utf8") == {"connect_timeout": 10}

    def test_env_override(self, monkeypatch):
        monkeypatch.setenv("DB_CONNECT_TIMEOUT_S", "3")
        assert connect_args("mysql+pymysql://h/db") == {"connect_timeout": 3}

    def test_non_positive_leaves_the_driver_default(self, monkeypatch):
        monkeypatch.setenv("DB_CONNECT_TIMEOUT_S", "0")
        assert connect_args("mysql+pymysql://h/db") == {}

    def test_caller_default_applies_when_env_unset(self):
        assert connect_args("mysql+pymysql://h/db", default_timeout_s=5) == {"connect_timeout": 5}

    def test_env_beats_caller_default(self, monkeypatch):
        monkeypatch.setenv("DB_CONNECT_TIMEOUT_S", "20")
        assert connect_args("mysql+pymysql://h/db", default_timeout_s=5) == {"connect_timeout": 20}

    def test_driver_that_rejects_the_kwarg_is_left_alone(self):
        assert connect_args("mysql+mysqlconnector://h/db") == {}

    def test_unsupported_backend_is_left_alone(self):
        assert connect_args("mssql+pyodbc://h/db") == {}

    @pytest.mark.parametrize(
        "url",
        [
            "mysql+pymysql://u:p@h:3306/db?connect_timeout=45",
            "postgresql+psycopg://u:p@h/db?sslmode=require&connect_timeout=60",
        ],
    )
    def test_url_connect_timeout_is_never_overridden(self, url, monkeypatch):
        monkeypatch.setenv("DB_CONNECT_TIMEOUT_S", "3")
        assert connect_args(url) == {}

    def test_get_engine_bounds_network_connects(self, monkeypatch):
        pytest.importorskip("psycopg")
        captured = _engine_kwargs(monkeypatch, "postgresql+psycopg://demo:demo@127.0.0.1:5432/nope")
        assert captured["connect_args"] == {"connect_timeout": 10}

    def test_get_engine_defers_to_a_url_that_sets_it(self, monkeypatch):
        pytest.importorskip("pymysql")
        captured = _engine_kwargs(
            monkeypatch, "mysql+pymysql://demo:demo@127.0.0.1:3306/nope?connect_timeout=45"
        )
        assert captured["connect_args"] == {}

    def test_sqlalchemy_connect_args_would_override_the_url(self):
        """Why a URL-set timeout must not be injected over: connect_args wins."""
        pytest.importorskip("pymysql")
        from sqlalchemy import create_engine, event

        url = "mysql+pymysql://u:p@127.0.0.1:3306/db?connect_timeout=45"
        seen: list[dict] = []

        class _Stop(Exception):
            pass

        def params(**kwargs) -> int | None:
            engine = create_engine(url, **kwargs)

            @event.listens_for(engine, "do_connect")
            def _capture(_dialect, _rec, _cargs, cparams):
                seen.append(dict(cparams))
                raise _Stop

            with pytest.raises(_Stop):
                engine.connect()
            return seen[-1].get("connect_timeout")

        assert params() == 45
        assert params(connect_args={"connect_timeout": 10}) == 10

    def test_pymysql_applies_its_own_default_when_unset(self):
        """Backs the docs: DB_CONNECT_TIMEOUT_S=0 is not 'unbounded' on pymysql."""
        pymysql = pytest.importorskip("pymysql")
        sig = inspect.signature(pymysql.connections.Connection.__init__)
        assert sig.parameters["connect_timeout"].default == 10


class TestPostgresUtcPin:
    """The session's UTC pin holds whatever the connection's first transaction does."""

    @pytest.fixture
    def tokyo(self, monkeypatch):
        """``get_engine`` on a Postgres URL whose sessions start in Asia/Tokyo."""
        configured = _server_db.configured_url()
        if _server_db.backend_dialect(configured) != "postgresql":
            pytest.skip("needs PW_TEST_DATABASE_URL to name a Postgres server")
        url = make_url(configured).update_query_dict({"options": "-c timezone=Asia/Tokyo"})
        bare = create_engine(url)
        try:
            with bare.connect() as conn:
                assert conn.execute(text("SHOW timezone")).scalar() == "Asia/Tokyo"
        finally:
            bare.dispose()
        monkeypatch.setattr(conn_mod, "_engine", None)
        engine = get_engine(url.render_as_string(hide_password=False))
        yield engine
        engine.dispose()

    @staticmethod
    def _zone() -> str:
        with transaction() as conn:
            return conn.execute(text("SHOW timezone")).scalar()

    def test_after_ping(self, tokyo):
        ping()
        assert self._zone() == "UTC"

    def test_after_a_first_transaction_that_raises(self, tokyo):
        with pytest.raises(RuntimeError), transaction():
            raise RuntimeError
        assert self._zone() == "UTC"

    def test_after_a_first_transaction_that_commits(self, tokyo):
        with transaction() as conn:
            conn.execute(text("SELECT 1"))
        assert self._zone() == "UTC"

    def test_on_each_connection_the_pool_opens(self, tokyo):
        with tokyo.connect() as first, tokyo.connect() as second:
            for conn in (first, second):
                conn.execute(text("SELECT 1"))
                conn.rollback()
                assert conn.execute(text("SHOW timezone")).scalar() == "UTC"


REDACTIONS = {
    "sqlite:///data/app.sqlite": "sqlite:///data/app.sqlite",
    "sqlite://": "sqlite://",
    "mysql://127.0.0.1/db": "mysql://127.0.0.1/db",
    "postgresql+psycopg:///db?host=/tmp": "postgresql+psycopg:///db?host=/tmp",
    "mysql://user@127.0.0.1/db": "mysql://***@127.0.0.1/db",
    "mysql://user:secret@127.0.0.1/db": "mysql://***@127.0.0.1/db",
    "mysql://:secret@127.0.0.1/db": "mysql://***@127.0.0.1/db",
    "mysql://user:pa/ss@127.0.0.1/db": "mysql://***@127.0.0.1/db",
    "mysql://user:p@ss@127.0.0.1/db": "mysql://***@127.0.0.1/db",
    "postgresql+psycopg://user:a/b@h:5432/db?sslmode=require&connect_timeout=3": (
        "postgresql+psycopg://***@h:5432/db?connect_timeout=3&sslmode=require"
    ),
    "postgresql+psycopg://user:secret@/db?host=/tmp": "postgresql+psycopg://***@/db?host=%2Ftmp",
    "mysql+pymysql://user:secret@[::1]:3306/db": "mysql+pymysql://***@[::1]:3306/db",
    "mysql://user:p@ss@[::1]:3306/db": "<unparsable database URL>",
    "not a url": "<unparsable database URL>",
}


@pytest.mark.parametrize("url", REDACTIONS)
def test_redact_url(url):
    assert conn_mod._redact_url(url) == REDACTIONS[url]


def test_redact_url_keeps_a_database_name_with_an_at_sign():
    assert conn_mod._redact_url("mysql://user:secret@h/d@b") in {
        "mysql://***@h/d@b",
        "mysql://***@h/d%40b",
    }


@pytest.mark.parametrize("scheme", ["mysql", "mysql+pymysql", "postgresql+psycopg"])
@pytest.mark.parametrize("cut", ["/", "@", ":", "?", "#", "&", "=", "%40", "%2F", " "])
@pytest.mark.parametrize("host", ["127.0.0.1", "h:5432", "[::1]:3306", ""])
@pytest.mark.parametrize("tail", ["/db", "/db?sslmode=require", "/db?host=/tmp", ""])
def test_redact_url_keeps_no_part_of_the_credentials(scheme, cut, host, tail):
    # SQLAlchemy reads a raw "/" in a username as the end of the host: no credentials, shown as given.
    user = "USRa" if cut == "/" else f"USRa{cut}USRb"
    shown = conn_mod._redact_url(f"{scheme}://{user}:PWa{cut}PWb@{host}{tail}")
    assert not [part for part in ("USRa", "USRb", "PWa", "PWb") if part in shown], shown
