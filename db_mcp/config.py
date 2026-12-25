"""Модель подключения и разбор settings.yaml для импорта в хранилище."""

import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from db_mcp.errors import ConfigError
from db_mcp.limits import DEFAULT_STATEMENT_TIMEOUT_MS

DRIVER_ALIASES: dict[str, str] = {
    "pgsql": "postgresql",
    "postgres": "postgresql",
    "postgresql": "postgresql",
    "pg": "postgresql",
    "mysql": "mysql",
    "mariadb": "mariadb",
    "maria": "mariadb",
    "sqlite": "sqlite",
    "sqlite3": "sqlite",
}

ALLOWED_OPERATIONS = frozenset(
    {"select", "insert", "update", "delete", "truncate", "drop", "create", "alter"}
)

_CONNECTION_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")


class AuthConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user: str = Field(min_length=1)
    password: str = ""

    @field_validator("user")
    @classmethod
    def strip_user(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("пустой user")
        return stripped


class SshConfig(BaseModel):
    """Прыжок до хоста базы. Пароль не обязателен, если задан key."""

    model_config = ConfigDict(extra="forbid")

    host: str = Field(min_length=1)
    port: int = Field(default=22, ge=1, le=65535)
    user: str = Field(min_length=1)
    key: str | None = None
    password: str | None = None

    @field_validator("host", "user")
    @classmethod
    def strip_text(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("пустое значение")
        return stripped

    @field_validator("key")
    @classmethod
    def strip_key(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None

    @model_validator(mode="after")
    def key_or_password(self) -> "SshConfig":
        if not self.key and not self.password:
            raise ValueError("для ssh нужен key или password")
        return self


class ConnectionConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host: str | None = None
    port: int | None = Field(default=None, ge=1, le=65535)
    driver: str
    auth: AuthConfig | None = None
    ssh: SshConfig | None = None
    databases: list[str] = Field(min_length=1)
    allow: list[str] = Field(default_factory=lambda: ["select"])
    statement_timeout_ms: int = Field(
        default=DEFAULT_STATEMENT_TIMEOUT_MS,
        ge=100,
        le=600_000,
    )

    @model_validator(mode="before")
    @classmethod
    def normalize(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            raise ValueError("подключение должно быть объектом")
        raw = dict(data)
        has_databases = "databases" in raw
        has_database = "database" in raw
        if has_databases and has_database:
            raise ValueError("укажите только одно из полей: database или databases")
        if not has_databases and has_database:
            raw["databases"] = raw.pop("database")
        if "databases" not in raw:
            raise ValueError("укажите database или databases")
        databases = raw["databases"]
        if isinstance(databases, str):
            raw["databases"] = [databases.strip()]
        elif isinstance(databases, list):
            raw["databases"] = [str(item).strip() for item in databases]
        allow = raw.get("allow", ["select"])
        if isinstance(allow, str):
            allow = [allow]
        if isinstance(allow, list):
            raw["allow"] = [str(item).strip().lower() for item in allow]
        driver = raw.get("driver")
        if isinstance(driver, str):
            raw["driver"] = driver.strip().lower()
        host = raw.get("host")
        if isinstance(host, str):
            raw["host"] = host.strip()
        return raw

    @model_validator(mode="after")
    def check(self) -> "ConnectionConfig":
        canonical = DRIVER_ALIASES.get(self.driver)
        if canonical is None:
            known = ", ".join(sorted(set(DRIVER_ALIASES)))
            raise ValueError(f"драйвер {self.driver!r} не поддерживается. Доступны: {known}")
        self.driver = canonical

        unknown = [item for item in self.allow if item not in ALLOWED_OPERATIONS]
        if unknown:
            allowed = ", ".join(sorted(ALLOWED_OPERATIONS))
            raise ValueError(f"неизвестные allow: {', '.join(unknown)}. Доступны: {allowed}")
        ordered: list[str] = []
        for item in self.allow:
            if item and item not in ordered:
                ordered.append(item)
        if not ordered:
            raise ValueError("allow не может быть пустым")
        self.allow = ordered

        seen: list[str] = []
        for name in self.databases:
            if name and name not in seen:
                seen.append(name)
        if not seen:
            raise ValueError("список баз пуст")
        self.databases = seen

        if self.driver == "sqlite":
            if self.ssh is not None:
                raise ValueError("ssh не поддерживается для sqlite")
            return self
        if not self.host:
            raise ValueError("host обязателен")
        if self.auth is None:
            raise ValueError("auth обязателен")
        if self.port is None:
            self.port = 5432 if self.driver == "postgresql" else 3306
        return self


def parse_connection(name: Any, body: Any) -> ConnectionConfig:
    if not isinstance(name, str) or not _CONNECTION_NAME.fullmatch(name):
        raise ConfigError(
            f"Имя подключения {name!r} недопустимо. Используйте латиницу, цифры, _ и -."
        )
    try:
        return ConnectionConfig.model_validate(body)
    except ValidationError as exc:
        err = exc.errors()[0]
        loc = ".".join(str(part) for part in err["loc"])
        place = f"{loc}: " if loc else ""
        raise ConfigError(f"Подключение {name}: {place}{err['msg']}") from exc


def load_yaml(path: Path) -> dict[str, ConnectionConfig]:
    """Подключения из settings.yaml. Относительные пути SQLite считаются от этого файла."""
    file = path.expanduser().resolve()
    if not file.is_file():
        raise ConfigError(f"Файл настроек не найден: {file}")
    try:
        loaded = yaml.safe_load(file.read_text(encoding="utf-8-sig"))
    except yaml.YAMLError as exc:
        # Текст ошибки YAML цитирует строку файла, а там может быть пароль.
        mark = getattr(exc, "problem_mark", None)
        where = f" (строка {mark.line + 1})" if mark is not None else ""
        raise ConfigError(f"settings.yaml не разобран{where}") from None
    if not isinstance(loaded, dict) or not loaded:
        raise ConfigError("settings.yaml должен содержать именованные подключения")
    connections = {name: parse_connection(name, body) for name, body in loaded.items()}
    for conn in connections.values():
        if conn.driver == "sqlite":
            conn.databases = [
                str((file.parent / Path(name).expanduser()).resolve()) for name in conn.databases
            ]
    return connections
