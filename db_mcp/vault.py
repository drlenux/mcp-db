"""Подключения в SQLite. Каждая запись, включая имя, зашифрована AES-256-GCM.

Ключ выводится из мастер-пароля через scrypt и на диск не попадает.
Сам пароль нигде не хранится: забытый пароль восстановить нельзя.
"""

import json
import os
import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from db_mcp.config import ConnectionConfig, parse_connection
from db_mcp.errors import ConfigError, VaultError, WrongPassword

MIN_PASSWORD_CHARS = 8
_SCRYPT_N = 2**17
_NONCE_BYTES = 12
_CHECK = b"db-mcp:v1:check"

_SCHEMA = """
CREATE TABLE meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    salt BLOB NOT NULL,
    check_blob BLOB NOT NULL
);
CREATE TABLE connections (id TEXT PRIMARY KEY, body BLOB NOT NULL);
"""


class Vault:
    def __init__(self, path: Path) -> None:
        self.path = path

    @property
    def exists(self) -> bool:
        return self.path.is_file() and self.path.stat().st_size > 0

    def create(self, password: str) -> bytes:
        """Создать пустое хранилище и вернуть его ключ."""
        if len(password) < MIN_PASSWORD_CHARS:
            raise VaultError(f"Пароль короче {MIN_PASSWORD_CHARS} символов.")
        if self.exists:
            raise VaultError(f"Хранилище уже есть: {self.path}")
        salt = secrets.token_bytes(16)
        key = _derive(password, salt)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Права задаём до записи: SQLite создал бы файл доступным всем на чтение.
        os.close(os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600))
        with self._db() as db:
            db.executescript("BEGIN IMMEDIATE;" + _SCHEMA)
            db.execute(
                "INSERT INTO meta (id, salt, check_blob) VALUES (1, ?, ?)",
                (salt, _encrypt(key, _CHECK, _CHECK)),
            )
        return key

    def unlock(self, password: str) -> bytes:
        """Проверить пароль и вернуть ключ."""
        with self._db() as db:
            row = db.execute("SELECT salt FROM meta").fetchone()
        if row is None:
            raise VaultError("Хранилище повреждено: нет служебной записи.")
        key = _derive(password, row[0])
        if not self.accepts(key):
            raise WrongPassword("Неверный пароль.")
        return key

    def accepts(self, key: bytes) -> bool:
        with self._db() as db:
            row = db.execute("SELECT check_blob FROM meta").fetchone()
        try:
            return row is not None and _decrypt(key, row[0], _CHECK) == _CHECK
        except InvalidTag:
            return False

    def load(self, key: bytes) -> dict[str, ConnectionConfig]:
        with self._db() as db:
            return {name: conn for _, name, conn in _records(db, key)}

    def put(self, key: bytes, name: str, conn: ConnectionConfig) -> None:
        """Добавить подключение или заменить одноимённое."""
        self.put_all(key, {name: conn})

    def put_all(self, key: bytes, connections: dict[str, ConnectionConfig]) -> None:
        for name, conn in connections.items():
            parse_connection(name, conn.model_dump())
            if conn.driver == "sqlite":
                paths = [Path(item).expanduser() for item in conn.databases]
                if not all(path.is_absolute() for path in paths):
                    raise ConfigError(f"Подключение {name}: для sqlite нужен полный путь к файлу.")
                conn.databases = [str(path) for path in paths]
        if not self.accepts(key):
            raise WrongPassword("Ключ не подходит к этому хранилищу.")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            ids = {name: row_id for row_id, name, _ in _records(db, key)}
            for name, conn in connections.items():
                row_id = ids.get(name) or secrets.token_hex(16)
                body = json.dumps({"name": name, "config": conn.model_dump()}, ensure_ascii=False)
                db.execute(
                    "INSERT OR REPLACE INTO connections (id, body) VALUES (?, ?)",
                    (row_id, _encrypt(key, body.encode(), row_id.encode())),
                )

    def delete(self, key: bytes, name: str) -> None:
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            ids = [row_id for row_id, found, _ in _records(db, key) if found == name]
            if not ids:
                raise VaultError(f"Подключение {name!r} не найдено.")
            db.executemany("DELETE FROM connections WHERE id = ?", [(item,) for item in ids])

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        if not self.path.is_file():
            raise VaultError(f"Хранилища ещё нет: {self.path}. Создайте его командой `db-mcp tui`.")
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        try:
            # Удалённые записи затираются нулями, а не остаются в свободных страницах.
            db.execute("PRAGMA secure_delete = ON")
            yield db
            if db.in_transaction:
                db.execute("COMMIT")
        except sqlite3.Error as exc:
            raise VaultError(f"Хранилище {self.path} не прочитано: {exc}") from exc
        finally:
            db.close()


def _records(db: sqlite3.Connection, key: bytes) -> list[tuple[str, str, ConnectionConfig]]:
    found = []
    for row_id, blob in db.execute("SELECT id, body FROM connections").fetchall():
        try:
            body = json.loads(_decrypt(key, blob, row_id.encode()))
        except InvalidTag:
            raise VaultError("Запись хранилища повреждена или подменена.") from None
        found.append((row_id, body["name"], parse_connection(body["name"], body["config"])))
    return sorted(found, key=lambda item: item[1])


def _derive(password: str, salt: bytes) -> bytes:
    return Scrypt(salt=salt, length=32, n=_SCRYPT_N, r=8, p=1).derive(password.encode())


def _encrypt(key: bytes, data: bytes, bound_to: bytes) -> bytes:
    nonce = secrets.token_bytes(_NONCE_BYTES)
    return nonce + AESGCM(key).encrypt(nonce, data, bound_to)


def _decrypt(key: bytes, blob: bytes, bound_to: bytes) -> bytes:
    return AESGCM(key).decrypt(blob[:_NONCE_BYTES], blob[_NONCE_BYTES:], bound_to)
