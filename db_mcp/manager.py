"""Пулы SQLAlchemy и SSH-туннели. Инструменты ходят сюда, а не в драйвер напрямую."""

import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, TypeVar

import paramiko
from sqlalchemy import create_engine, event
from sqlalchemy.engine import URL, Connection, Engine
from sqlalchemy.exc import DBAPIError, OperationalError, SQLAlchemyError
from sqlalchemy.pool import NullPool
from sshtunnel import SSHTunnelForwarder

from db_mcp.config import ConnectionConfig, SshConfig
from db_mcp.errors import DbError, UserFacingError
from db_mcp.guard import CheckedSql, check_sql
from db_mcp.limits import MAX_ROW_LIMIT
from db_mcp.metadata import TableDetails, TablePage, describe_table, list_schemas, list_tables
from db_mcp.redact import redact
from db_mcp.values import Scalar, serialize

logger = logging.getLogger("db_mcp")

Mode = Literal["read", "write"]
T = TypeVar("T")

# ssh-rsa последним: по нему paramiko согласует только старую подпись SHA-1.
_HOST_KEY_ORDER = (
    "ssh-ed25519",
    "ecdsa-sha2-nistp256",
    "ecdsa-sha2-nistp384",
    "ecdsa-sha2-nistp521",
    "ssh-rsa",
)
_MYSQL_LOST = frozenset({2002, 2003, 2006, 2013})


@dataclass(frozen=True)
class SqlResult:
    connection: str
    database: str
    operation: str
    columns: list[str]
    rows: list[dict[str, Scalar]]
    row_count: int
    truncated: bool
    note: str | None


@dataclass
class _Slot:
    """Открытые ресурсы одного подключения. Свой замок, чтобы медленный SSH не держал остальных."""

    config: ConnectionConfig
    lock: threading.RLock = field(default_factory=threading.RLock)
    engines: dict[str, Engine] = field(default_factory=dict)
    tunnel: Any = None

    def close(self) -> None:
        with self.lock:
            for engine in self.engines.values():
                engine.dispose()
            self.engines.clear()
            if self.tunnel is not None:
                try:
                    self.tunnel.stop(force=True)
                except Exception:
                    logger.warning("Не удалось закрыть SSH-туннель", exc_info=True)
                self.tunnel = None


class ConnectionManager:
    """source зовётся на каждый запрос: правки и блокировка хранилища действуют сразу."""

    def __init__(self, source: Callable[[], dict[str, ConnectionConfig]]) -> None:
        self._source = source
        self._lock = threading.Lock()
        self._slots: dict[str, _Slot] = {}

    def close(self) -> None:
        with self._lock:
            slots = list(self._slots.values())
            self._slots.clear()
        for slot in slots:
            slot.close()

    def connections(self) -> dict[str, ConnectionConfig]:
        try:
            current = self._source()
        except UserFacingError:
            self.close()
            raise
        with self._lock:
            stale = [name for name, slot in self._slots.items() if current.get(name) != slot.config]
            closing = [self._slots.pop(name) for name in stale]
        for slot in closing:
            slot.close()
        return current

    def resolve(self, name: str, database: str | None) -> tuple[ConnectionConfig, str]:
        connections = self.connections()
        conn = connections.get(name)
        if conn is None:
            known = ", ".join(sorted(connections)) or "нет"
            raise DbError(f"Подключение {name!r} не найдено. Доступны: {known}.")
        if database is None:
            if len(conn.databases) != 1:
                listed = ", ".join(conn.databases)
                raise DbError(f"Укажите database. Для {name} доступны: {listed}.")
            return conn, conn.databases[0]
        if database not in conn.databases:
            listed = ", ".join(conn.databases)
            raise DbError(f"База {database!r} не разрешена для {name}. Доступны: {listed}.")
        return conn, database

    def ping(self, name: str, database: str) -> int:
        """Открыть соединение и вернуть время ответа в миллисекундах."""
        conn, database = self.resolve(name, database)
        started = time.monotonic()
        with self._open(name, conn, database, "read") as db:
            db.exec_driver_sql("SELECT 1").scalar_one()
        return int((time.monotonic() - started) * 1000)

    def list_schemas(self, name: str, database: str | None) -> tuple[str, list[str]]:
        return self._metadata(name, database, "list_schemas", list_schemas)

    def list_tables(
        self,
        name: str,
        database: str | None,
        schema_name: str | None,
        limit: int,
        offset: int,
    ) -> tuple[str, TablePage]:
        limit = _clamp_limit(limit)

        def read(db: Connection, driver: str, resolved: str) -> TablePage:
            return list_tables(db, driver, resolved, schema_name, limit, offset)

        return self._metadata(name, database, "list_tables", read)

    def describe_table(
        self,
        name: str,
        database: str | None,
        table: str,
        schema_name: str | None,
    ) -> TableDetails:
        def read(db: Connection, driver: str, resolved: str) -> TableDetails:
            return describe_table(db, driver, resolved, table, schema_name)

        return self._metadata(name, database, "describe_table", read)[1]

    def run_sql(
        self,
        name: str,
        database: str | None,
        sql: str,
        limit: int,
        mode: Mode,
    ) -> SqlResult:
        conn, database = self.resolve(name, database)
        try:
            checked = check_sql(sql, driver=conn.driver, allow=set(conn.allow), mode=mode)
        except UserFacingError:
            logger.warning("%s %s/%s: отклонён проверкой SQL", mode, name, database)
            raise
        limit = _clamp_limit(limit)
        with (
            _logged(f"{mode} {checked.operation} {name}/{database}"),
            self._open(name, conn, database, mode) as db,
        ):
            return _collect(db, name, database, checked, sql, limit, mode)

    def _metadata(
        self, name: str, database: str | None, label: str, fn: Callable[[Connection, str, str], T]
    ) -> tuple[str, T]:
        conn, database = self.resolve(name, database)
        if "select" not in conn.allow:
            raise DbError(f"У подключения {name} нет allow: select, чтение метаданных запрещено.")
        with (
            _logged(f"{label} {name}/{database}"),
            self._open(name, conn, database, "read") as db,
        ):
            return database, fn(db, conn.driver, database)

    @contextmanager
    def _open(
        self, name: str, conn: ConnectionConfig, database: str, mode: Mode
    ) -> Iterator[Connection]:
        slot = self._slot(name, conn)
        engine = self._engine(name, slot, database, mode)
        try:
            with engine.connect() as db:
                _prepare(db, conn, mode)
                yield db
                if mode == "write":
                    db.commit()
        except SQLAlchemyError as exc:
            message = _db_error(name, database, conn, exc)
            if conn.ssh is not None and _connection_lost(exc):
                slot.close()
                message += " SSH-туннель сброшен, повторите запрос."
            raise DbError(message) from exc

    def _slot(self, name: str, conn: ConnectionConfig) -> _Slot:
        with self._lock:
            slot = self._slots.get(name)
            if slot is not None and slot.config == conn:
                return slot
            fresh = self._slots[name] = _Slot(conn)
        if slot is not None:
            slot.close()
        return fresh

    def _engine(self, name: str, slot: _Slot, database: str, mode: Mode) -> Engine:
        conn = slot.config
        with slot.lock:
            if conn.driver == "sqlite":
                _check_sqlite_file(Path(database), mode)
            elif conn.ssh is not None and (slot.tunnel is None or not slot.tunnel.is_active):
                # Движки смотрят на порт старого туннеля, поэтому закрываем и их.
                slot.close()
                slot.tunnel = _start_tunnel(name, conn, conn.ssh)
            engine = slot.engines.get(database)
            if engine is None:
                engine = slot.engines[database] = _create_engine(conn, database, slot.tunnel)
            return engine


def _create_engine(conn: ConnectionConfig, database: str, tunnel: Any) -> Engine:
    if conn.driver == "sqlite":
        engine = create_engine(
            URL.create("sqlite", database=database),
            poolclass=NullPool,
            connect_args={"check_same_thread": False, "timeout": 30},
        )

        @event.listens_for(engine, "connect")
        def _foreign_keys(dbapi_connection: Any, _record: Any) -> None:
            dbapi_connection.execute("PRAGMA foreign_keys = ON")

        return engine

    assert conn.auth is not None
    host, port = conn.host, conn.port
    if tunnel is not None:
        host, port = "127.0.0.1", int(tunnel.local_bind_port)
    url = URL.create(
        "postgresql+psycopg" if conn.driver == "postgresql" else "mysql+pymysql",
        username=conn.auth.user,
        password=conn.auth.password,
        host=host,
        port=port,
        database=database,
    )
    return create_engine(
        url,
        pool_size=2,
        max_overflow=1,
        pool_pre_ping=True,
        pool_recycle=300,
        connect_args=_connect_args(conn),
    )


def _connect_args(conn: ConnectionConfig) -> dict[str, Any]:
    if conn.driver == "postgresql":
        # prepare_threshold=None нужен для pgbouncer (обычно это порт 6432).
        return {
            "connect_timeout": 10,
            "prepare_threshold": None,
            "application_name": "db_mcp",
        }
    # Чуть дольше серверного таймаута, чтобы первым сработал он.
    socket_timeout = conn.statement_timeout_ms // 1000 + 5
    return {
        "connect_timeout": 10,
        "read_timeout": socket_timeout,
        "write_timeout": socket_timeout,
        "charset": "utf8mb4",
    }


def _check_sqlite_file(path: Path, mode: Mode) -> None:
    if path.exists():
        return
    if mode == "read":
        raise DbError(f"Файл SQLite не найден: {path}")
    if not path.parent.is_dir():
        raise DbError(f"Каталог для SQLite не найден: {path.parent}")


def _prepare(db: Connection, conn: ConnectionConfig, mode: Mode) -> None:
    """Таймаут и запрет записи на уровне самой базы, до запроса пользователя."""
    timeout_ms = conn.statement_timeout_ms
    if conn.driver == "sqlite":
        if mode == "read":
            db.exec_driver_sql("PRAGMA query_only = ON")
        deadline = time.monotonic() + timeout_ms / 1000
        raw = db.connection.driver_connection
        assert raw is not None
        raw.set_progress_handler(lambda: int(time.monotonic() > deadline), 10_000)
        return
    if conn.driver == "postgresql":
        if mode == "read":
            db.exec_driver_sql("SET TRANSACTION READ ONLY")
        # LOCAL: иначе pgbouncer отдаст эту настройку чужой сессии.
        db.exec_driver_sql(f"SET LOCAL statement_timeout = {timeout_ms}")
        return
    try:
        # Смотрим на сам сервер: MariaDB часто записывают как mysql.
        if getattr(db.dialect, "is_mariadb", False):
            db.exec_driver_sql(f"SET SESSION max_statement_time = {timeout_ms / 1000}")
        else:
            db.exec_driver_sql(f"SET SESSION MAX_EXECUTION_TIME = {timeout_ms}")
    except OperationalError as exc:
        if _connection_lost(exc):
            raise
        logger.warning("Сервер не поддерживает таймаут запроса, действует только таймаут сокета")
    if mode == "read":
        db.exec_driver_sql("START TRANSACTION READ ONLY")


def _collect(
    db: Connection,
    name: str,
    database: str,
    checked: CheckedSql,
    sql: str,
    limit: int,
    mode: Mode,
) -> SqlResult:
    # no_parameters: ':x' и '%' в тексте — часть SQL, а не параметры.
    options: dict[str, Any] = {"no_parameters": True}
    if mode == "read" and checked.streamable:
        # Без серверного курсора драйвер загрузит весь результат, а не limit строк.
        options["stream_results"] = True
        options["max_row_buffer"] = limit + 1
    result = db.exec_driver_sql(sql, execution_options=options)
    if not result.returns_rows:
        affected = result.rowcount
        known = affected is not None and affected >= 0
        return SqlResult(
            connection=name,
            database=database,
            operation=checked.operation,
            columns=[],
            rows=[],
            row_count=int(affected) if known else 0,
            truncated=False,
            note=None if known else "Драйвер не сообщил число затронутых строк.",
        )
    columns = _unique_names([str(column) for column in result.keys()])  # noqa: SIM118
    fetched = result.fetchmany(limit + 1)
    truncated = len(fetched) > limit
    rows = [
        dict(zip(columns, (serialize(value) for value in row), strict=True))
        for row in fetched[:limit]
    ]
    count = len(rows)
    if mode == "write" and result.rowcount is not None and result.rowcount >= 0:
        count = int(result.rowcount)
    result.close()
    note = None
    if truncated and mode == "write":
        note = "Оператор уже выполнен и зафиксирован. В rows только первые строки результата."
    elif truncated:
        note = "Есть ещё строки. Сузьте WHERE или увеличьте limit."
    return SqlResult(
        connection=name,
        database=database,
        operation=checked.operation,
        columns=columns,
        rows=rows,
        row_count=count,
        truncated=truncated,
        note=note,
    )


def _unique_names(names: list[str]) -> list[str]:
    """id, id -> id, id_2: иначе вторая колонка затирает первую в словаре строки."""
    taken = set(names)
    seen: set[str] = set()
    result: list[str] = []
    for name in names:
        candidate, number = name, 2
        while candidate in seen or (candidate != name and candidate in taken):
            candidate = f"{name}_{number}"
            number += 1
        seen.add(candidate)
        result.append(candidate)
    return result


def _start_tunnel(name: str, conn: ConnectionConfig, ssh: SshConfig) -> Any:
    kwargs: dict[str, Any] = {
        "ssh_address_or_host": (ssh.host, ssh.port),
        "ssh_username": ssh.user,
        "ssh_host_key": known_host_key(ssh.host, ssh.port),
        "remote_bind_address": (conn.host, conn.port),
        "local_bind_address": ("127.0.0.1", 0),
        "set_keepalive": 15.0,
        "allow_agent": True,
    }
    if ssh.key:
        key_path = Path(ssh.key).expanduser()
        if not key_path.is_file():
            raise DbError(f"SSH-ключ не найден: {key_path}")
        kwargs["ssh_pkey"] = str(key_path)
    if ssh.password:
        kwargs["ssh_password"] = ssh.password
    try:
        tunnel = SSHTunnelForwarder(**kwargs)
        tunnel.start()
    except Exception as exc:
        logger.error("SSH-туннель %s не открылся: %s", name, type(exc).__name__)
        raise DbError(
            f"SSH-туннель для {name} ({ssh.user}@{ssh.host}:{ssh.port}) не открылся: "
            f"{redact(str(exc), conn)[:2000]}"
        ) from exc
    logger.info("SSH-туннель %s открыт", name)
    return tunnel


def known_host_key(host: str, port: int, file: Path | None = None) -> paramiko.PKey:
    """Ключ сервера из known_hosts. Без него нельзя отличить бастион от подмены."""
    path = file or Path.home() / ".ssh" / "known_hosts"
    known = paramiko.HostKeys()
    if path.is_file():
        known.load(str(path))
    target = host if port == 22 else f"[{host}]:{port}"
    keys = known.lookup(target) or {}
    for kind in _HOST_KEY_ORDER:
        key = keys.get(kind)
        if key is not None:
            return key
    raise DbError(
        f"SSH-сервера {target} нет в {path}. Подключитесь один раз вручную "
        f"(ssh -p {port} {host}), сверьте отпечаток ключа и повторите."
    )


def _connection_lost(exc: SQLAlchemyError) -> bool:
    if not isinstance(exc, DBAPIError):
        return False
    if exc.connection_invalidated:
        return True
    if not isinstance(exc, OperationalError):
        return False
    if hasattr(exc.orig, "sqlstate"):
        # psycopg: ошибка сервера всегда с кодом, без кода — обрыв или отказ соединения.
        return exc.orig.sqlstate is None
    args = getattr(exc.orig, "args", ())
    return bool(args) and args[0] in _MYSQL_LOST


def _db_error(name: str, database: str, conn: ConnectionConfig, exc: Exception) -> str:
    where = f"{conn.host}:{conn.port}" if conn.host else database
    if conn.ssh is not None:
        where = f"ssh {conn.ssh.user}@{conn.ssh.host}:{conn.ssh.port} -> {where}"
    detail = redact(str(exc), conn).splitlines()[0][:2000]
    return f"{name}/{database} ({where}): {detail}"


@contextmanager
def _logged(label: str) -> Iterator[None]:
    """В журнал идут операция, время и класс ошибки. Текст SQL и данные — никогда."""
    started = time.monotonic()
    try:
        yield
    except Exception as exc:
        cause = exc.__cause__
        orig = getattr(cause, "orig", None) or cause or exc
        logger.error("%s: ошибка %s", label, type(orig).__name__)
        raise
    logger.info("%s: %d мс", label, (time.monotonic() - started) * 1000)


def _clamp_limit(limit: int) -> int:
    if limit < 1:
        raise DbError("limit должен быть >= 1")
    return min(limit, MAX_ROW_LIMIT)
