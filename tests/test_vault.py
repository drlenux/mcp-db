import stat
import subprocess
import sys

import pytest

from db_mcp import agent
from db_mcp.config import ConnectionConfig, parse_connection
from db_mcp.errors import ConfigError, VaultError, VaultLocked, WrongPassword
from db_mcp.home import Home
from db_mcp.vault import Vault

PASSWORD = "correct horse"


def _conn(password: str = "db-secret") -> ConnectionConfig:
    body = {
        "driver": "pgsql",
        "host": "db.internal",
        "database": ["app"],
        "auth": {"user": "app", "password": password},
    }
    return parse_connection("prod-env", body)


def test_roundtrip_and_nothing_readable_on_disk(home: Home) -> None:
    vault = Vault(home.vault)
    key = vault.create(PASSWORD)
    vault.put(key, "prod-env", _conn())
    assert vault.unlock(PASSWORD) == key
    assert vault.load(key) == {"prod-env": _conn()}

    raw = home.vault.read_bytes()
    for text in ("prod-env", "db.internal", "db-secret", "postgresql", PASSWORD):
        assert text.encode() not in raw
    assert stat.S_IMODE(home.vault.stat().st_mode) == 0o600
    assert stat.S_IMODE(home.root.stat().st_mode) == 0o700


def test_wrong_and_short_password(home: Home) -> None:
    vault = Vault(home.vault)
    with pytest.raises(VaultError, match="короче"):
        vault.create("short")
    vault.create(PASSWORD)
    with pytest.raises(WrongPassword):
        vault.unlock(PASSWORD + "!")
    with pytest.raises(VaultError, match="уже есть"):
        vault.create(PASSWORD)


def test_wrong_key_cannot_write(home: Home) -> None:
    vault = Vault(home.vault)
    vault.create(PASSWORD)
    with pytest.raises(WrongPassword):
        vault.put(b"\0" * 32, "prod-env", _conn())


def test_replace_and_delete(home: Home) -> None:
    vault = Vault(home.vault)
    key = vault.create(PASSWORD)
    vault.put(key, "one", _conn("a"))
    vault.put(key, "one", _conn("b"))
    vault.put(key, "two", _conn())
    assert vault.load(key)["one"] == _conn("b")
    vault.delete(key, "one")
    assert set(vault.load(key)) == {"two"}
    with pytest.raises(VaultError, match="не найдено"):
        vault.delete(key, "one")


def test_swapped_records_are_detected(home: Home) -> None:
    vault = Vault(home.vault)
    key = vault.create(PASSWORD)
    vault.put_all(key, {"test": _conn("a"), "prod": _conn("b")})
    with vault._db() as db:
        rows = db.execute("SELECT id, body FROM connections").fetchall()
        db.execute("UPDATE connections SET body = ? WHERE id = ?", (rows[0][1], rows[1][0]))
    with pytest.raises(VaultError, match="подменена"):
        vault.load(key)


def test_sqlite_needs_full_path(home: Home) -> None:
    vault = Vault(home.vault)
    key = vault.create(PASSWORD)
    conn = parse_connection("file", {"driver": "sqlite", "database": "a.db"})
    with pytest.raises(ConfigError, match="полный путь"):
        vault.put(key, "file", conn)


def test_agent_unlock_and_lock(home: Home) -> None:
    vault = Vault(home.vault)
    with pytest.raises(VaultLocked):
        agent.load_connections(home)
    key = vault.create(PASSWORD)
    vault.put(key, "prod-env", _conn())
    with pytest.raises(VaultLocked):
        agent.load_connections(home)

    agent.unlock(home, key)
    assert stat.S_IMODE(home.socket.stat().st_mode) == 0o600
    assert set(agent.load_connections(home)) == {"prod-env"}
    agent.unlock(home, key)
    assert agent.get_key(home) == key

    assert agent.lock(home) is True
    assert agent.lock(home) is False
    with pytest.raises(VaultLocked):
        agent.load_connections(home)


def test_key_of_another_vault_means_locked(home: Home) -> None:
    Vault(home.vault).create(PASSWORD)
    agent.unlock(home, b"\1" * 32)
    with pytest.raises(VaultLocked):
        agent.load_connections(home)


def test_status_forgets_dead_servers(home: Home) -> None:
    with home.registered("stdio"):
        assert [item.transport for item in home.servers()] == ["stdio"]
    assert home.servers() == []
    dead = subprocess.Popen([sys.executable, "-c", ""])
    dead.wait()
    (home.servers_dir / f"{dead.pid}.json").write_text('{"transport": "stdio", "started": 1}')
    assert home.servers() == []
