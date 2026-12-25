from pathlib import Path

import pytest

from db_mcp.config import load_yaml
from db_mcp.errors import ConfigError

ROOT = Path(__file__).resolve().parents[1]


def test_example_and_aliases(tmp_path: Path) -> None:
    path = tmp_path / "settings.yaml"
    path.write_text(
        """
mysql_app:
  host: 127.0.0.1
  driver: mysql
  auth:
    user: app
    password: secret
  database: app
  allow: select
file_db:
  driver: sqlite3
  databases: local.sqlite
""",
        encoding="utf-8",
    )
    settings = load_yaml(path)
    mysql = settings["mysql_app"]
    assert mysql.driver == "mysql"
    assert mysql.port == 3306
    assert mysql.databases == ["app"]
    assert mysql.allow == ["select"]
    sqlite = settings["file_db"]
    assert sqlite.driver == "sqlite"
    assert sqlite.databases == [str(tmp_path.resolve() / "local.sqlite")]
    assert sqlite.allow == ["select"]


def test_both_database_keys_rejected(tmp_path: Path) -> None:
    path = tmp_path / "settings.yaml"
    path.write_text(
        """
db:
  driver: sqlite
  database: a.db
  databases: [b.db]
""",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="только одно"):
        load_yaml(path)


def test_ssh_requires_key_or_password(tmp_path: Path) -> None:
    path = tmp_path / "settings.yaml"
    path.write_text(
        """
db:
  host: 10.0.0.1
  driver: pgsql
  auth:
    user: app
    password: secret
  database: [app]
  ssh:
    host: bastion
    user: alex
""",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="key или password"):
        load_yaml(path)


def test_broken_yaml_does_not_quote_the_file(tmp_path: Path) -> None:
    path = tmp_path / "settings.yaml"
    path.write_text("db:\n  auth: {password: hunter2-secret\n  x: [", encoding="utf-8")
    with pytest.raises(ConfigError) as caught:
        load_yaml(path)
    assert "hunter2" not in str(caught.value)


def test_example_file_is_valid() -> None:
    assert set(load_yaml(ROOT / "settings.example.yaml")) >= {"localhost", "behind_ssh"}
