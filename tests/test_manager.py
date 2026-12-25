import logging
from collections.abc import Iterator
from pathlib import Path

import paramiko
import pytest

from db_mcp import manager as manager_module
from db_mcp.config import ConnectionConfig, parse_connection
from db_mcp.errors import DbError, VaultLocked
from db_mcp.manager import ConnectionManager, _unique_names, known_host_key
from db_mcp.values import serialize


class Source:
    def __init__(self, connections: dict[str, ConnectionConfig]) -> None:
        self.connections = connections
        self.locked = False

    def __call__(self) -> dict[str, ConnectionConfig]:
        if self.locked:
            raise VaultLocked("заперто")
        return self.connections


def _sqlite(path: Path, **extra: object) -> ConnectionConfig:
    body = {
        "driver": "sqlite",
        "database": str(path),
        "allow": ["select", "insert", "create"],
        **extra,
    }
    return parse_connection("w", body)


@pytest.fixture
def db(tmp_path: Path) -> Iterator[ConnectionManager]:
    manager = ConnectionManager(Source({"w": _sqlite(tmp_path / "a.db")}))
    manager.run_sql("w", None, "CREATE TABLE t (id INTEGER, body TEXT)", 5, "write")
    yield manager
    manager.close()


def test_colons_and_percents_are_plain_sql(db: ConnectionManager) -> None:
    db.run_sql("w", None, """INSERT INTO t VALUES (1, '{"a":1,"b":":x 10%"}')""", 5, "write")
    rows = db.run_sql("w", None, "SELECT body FROM t WHERE body LIKE '%:x%'", 5, "read").rows
    assert rows == [{"body": '{"a":1,"b":":x 10%"}'}]


def test_duplicate_columns_survive(db: ConnectionManager) -> None:
    result = db.run_sql("w", None, "SELECT 1 AS id, 2 AS id", 5, "read")
    assert result.columns == ["id", "id_2"]
    assert result.rows == [{"id": 1, "id_2": 2}]
    assert _unique_names(["id", "id", "id_2"]) == ["id", "id_3", "id_2"]


def test_database_itself_refuses_writes_in_read_mode(
    db: ConnectionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Представим, что проверка SQL что-то пропустила.
    passed = manager_module.CheckedSql(operation="select", streamable=False)
    monkeypatch.setattr(manager_module, "check_sql", lambda *_, **__: passed)
    with pytest.raises(DbError, match="readonly"):
        db.run_sql("w", None, "INSERT INTO t VALUES (1, 'x')", 5, "read")


def test_sqlite_timeout(tmp_path: Path) -> None:
    conn = _sqlite(tmp_path / "a.db", statement_timeout_ms=100)
    (tmp_path / "a.db").touch()
    endless = "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n) SELECT max(x) FROM n"
    with pytest.raises(DbError, match="interrupted"):
        ConnectionManager(Source({"w": conn})).run_sql("w", None, endless, 5, "read")


def test_read_does_not_create_sqlite_file(tmp_path: Path) -> None:
    path = tmp_path / "missing.db"
    with pytest.raises(DbError, match="не найден"):
        ConnectionManager(Source({"w": _sqlite(path)})).run_sql("w", None, "SELECT 1", 5, "read")
    assert not path.exists()


def test_values() -> None:
    assert serialize({"a": True, "b": None}) == '{"a": true, "b": null}'
    assert serialize([1, "ы"]) == '[1, "ы"]'
    assert serialize(b"\x01\xff") == "01ff"
    blob = serialize(b"\0" * 100_000)
    assert isinstance(blob, str)
    assert len(blob) < 2_100
    assert blob.endswith("[truncated]")


def test_log_has_no_sql_or_data(db: ConnectionManager, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="db_mcp"):
        db.run_sql("w", None, "INSERT INTO t VALUES (1, 'hidden-value')", 5, "write")
        with pytest.raises(DbError):
            db.run_sql("w", None, "SELECT hidden_column FROM t", 5, "read")
    assert "write insert w/" in caplog.text
    assert "OperationalError" in caplog.text
    assert "hidden" not in caplog.text


class FakeTunnel:
    opened: list["FakeTunnel"] = []

    def __init__(self) -> None:
        self.is_active = True
        self.local_bind_port = 40_000 + len(self.opened)
        self.opened.append(self)

    def stop(self, force: bool = False) -> None:
        self.is_active = False


@pytest.fixture
def remote(monkeypatch: pytest.MonkeyPatch) -> tuple[ConnectionManager, Source]:
    FakeTunnel.opened = []
    monkeypatch.setattr(manager_module, "_start_tunnel", lambda *_: FakeTunnel())
    body = {
        "driver": "pgsql",
        "host": "db",
        "databases": ["one", "two"],
        "auth": {"user": "app", "password": "x"},
        "ssh": {"host": "bastion", "user": "alex", "password": "x"},
    }
    source = Source({"r": parse_connection("r", body)})
    return ConnectionManager(source), source


def _port(manager: ConnectionManager, source: Source, database: str) -> int | None:
    manager.connections()
    slot = manager._slot("r", source.connections["r"])
    return manager._engine("r", slot, database, "read").url.port


def test_dead_tunnel_is_replaced(remote: tuple[ConnectionManager, Source]) -> None:
    manager, source = remote
    assert _port(manager, source, "one") == 40_000
    assert _port(manager, source, "two") == 40_000
    FakeTunnel.opened[0].is_active = False
    assert _port(manager, source, "one") == 40_001
    assert _port(manager, source, "two") == 40_001


def test_lock_and_edit_close_tunnels(remote: tuple[ConnectionManager, Source]) -> None:
    manager, source = remote
    _port(manager, source, "one")
    source.locked = True
    with pytest.raises(VaultLocked):
        manager.connections()
    assert FakeTunnel.opened[0].is_active is False

    source.locked = False
    _port(manager, source, "one")
    source.connections = {}
    manager.connections()
    assert FakeTunnel.opened[1].is_active is False


def test_unreachable_server_resets_tunnel(remote: tuple[ConnectionManager, Source]) -> None:
    manager, _ = remote
    with pytest.raises(DbError, match="повторите запрос"):
        manager.run_sql("r", "one", "SELECT 1", 5, "read")
    assert FakeTunnel.opened[0].is_active is False


def test_known_host_key(tmp_path: Path) -> None:
    key = paramiko.ECDSAKey.generate()
    file = tmp_path / "known_hosts"
    file.write_text(f"bastion {key.get_name()} {key.get_base64()}\n")
    assert known_host_key("bastion", 22, file) == key
    with pytest.raises(DbError, match="отпечаток"):
        known_host_key("bastion", 2222, file)
    with pytest.raises(DbError, match="отпечаток"):
        known_host_key("other", 22, file)
