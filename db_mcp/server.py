"""Инструменты MCP: метаданные и один SQL-оператор в рамках allow."""

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from db_mcp import __version__
from db_mcp.config import ConnectionConfig
from db_mcp.errors import UserFacingError
from db_mcp.limits import DEFAULT_ROW_LIMIT, MAX_OFFSET, MAX_ROW_LIMIT, SQL_MAX_CHARS
from db_mcp.manager import ConnectionManager
from db_mcp.values import Scalar

INSTRUCTIONS = """\
Работаешь с базами из зашифрованного хранилища этого сервера.
Порядок: db_list_connections, затем схемы и таблицы, затем db_describe_table,
затем db_query или db_execute.
Имена connection и database бери только из db_list_connections.
db_query — один читающий оператор (SELECT, SHOW, DESCRIBE, EXPLAIN), без commit.
db_execute — одна запись или DDL, только если операция есть в allow подключения.
Несколько операторов в одном SQL запрещены.
Если хранилище заперто, попроси пользователя открыть его в своём терминале и подожди.
Мастер-пароль, пароли баз, ключи SSH и строки подключения не запрашивай и не выводи.
"""

_READ = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=True,
)
_WRITE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=False,
    open_world_hint=True,
)


class ConnectionInfo(BaseModel):
    name: str
    driver: str
    host: str | None = None
    port: int | None = None
    databases: list[str]
    allow: list[str]
    ssh: bool
    ssh_via: str | None = None


class ConnectionList(BaseModel):
    connections: list[ConnectionInfo]


class SchemaList(BaseModel):
    connection: str
    database: str
    schemas: list[str]


class TableInfo(BaseModel):
    schema_name: str
    name: str
    kind: str


class TableList(BaseModel):
    connection: str
    database: str
    total: int
    count: int
    offset: int
    tables: list[TableInfo]
    has_more: bool
    next_offset: int | None = None


class ColumnInfo(BaseModel):
    name: str
    data_type: str
    nullable: bool
    default: str | None = None
    primary_key: bool


class IndexInfo(BaseModel):
    name: str
    definition: str
    unique: bool


class TableDescription(BaseModel):
    connection: str
    database: str
    schema_name: str
    table: str
    columns: list[ColumnInfo]
    indexes: list[IndexInfo]


class QueryResult(BaseModel):
    connection: str
    database: str
    operation: str
    columns: list[str]
    rows: list[dict[str, Scalar]]
    row_count: int = Field(
        description="Для SELECT это число строк в ответе, для записи — rowcount."
    )
    truncated: bool
    note: str | None = None


@dataclass
class AppState:
    manager: ConnectionManager


def create_server(source: Callable[[], dict[str, ConnectionConfig]]) -> MCPServer:
    """source отдаёт текущие подключения или бросает VaultLocked."""
    manager = ConnectionManager(source)

    @asynccontextmanager
    async def lifespan(_server: MCPServer) -> AsyncIterator[AppState]:
        try:
            yield AppState(manager=manager)
        finally:
            manager.close()

    mcp = MCPServer(
        "db_mcp",
        instructions=INSTRUCTIONS,
        version=__version__,
        lifespan=lifespan,
    )

    async def run(func: Callable[..., Any], *args: Any) -> Any:
        try:
            return await asyncio.to_thread(func, *args)
        except UserFacingError as exc:
            raise ToolError(str(exc)) from exc

    def connection_list() -> ConnectionList:
        return ConnectionList(
            connections=[_connection_info(*item) for item in manager.connections().items()]
        )

    @mcp.tool(title="Список подключений", annotations=_READ)
    async def db_list_connections() -> ConnectionList:
        """Подключения из хранилища без паролей, ключей и строки подключения.

        С этого инструмента начинай. Дальше name — это connection,
        элемент databases — это database.

        Returns:
            ConnectionList: name, driver, host, port, databases, allow, ssh, ssh_via.
        """
        return await run(connection_list)

    @mcp.tool(title="Список схем", annotations=_READ)
    async def db_list_schemas(
        connection: str,
        ctx: Context[AppState],
        database: str | None = None,
    ) -> SchemaList:
        """Схемы внутри уже открытой базы.

        Для PostgreSQL это схемы (public и другие).
        Для MySQL и SQLite возвращается сама база или main.
        database можно не передавать, только если у подключения одна база.

        Args:
            connection: Имя из db_list_connections, например localhost или test3.
            database: База из списка подключения.

        Returns:
            SchemaList: connection, database, schemas.
        """
        state = _need(ctx)
        resolved, schemas = await run(state.manager.list_schemas, connection, database)
        return SchemaList(connection=connection, database=resolved, schemas=schemas)

    @mcp.tool(title="Список таблиц", annotations=_READ)
    async def db_list_tables(
        connection: str,
        ctx: Context[AppState],
        database: str | None = None,
        schema_name: str | None = None,
        limit: int = DEFAULT_ROW_LIMIT,
        offset: int = 0,
    ) -> TableList:
        """Таблицы и представления подключения, постранично.

        Args:
            connection: Имя подключения из db_list_connections.
            database: База из списка. Можно не указывать, если она одна.
            schema_name: Схема PostgreSQL. Для MySQL не нужна, для SQLite только main.
            limit: Сколько имён вернуть.
            offset: Сколько имён пропустить.

        Returns:
            TableList: total, count, offset, tables, has_more, next_offset.
        """
        _bounds(limit, offset)
        state = _need(ctx)
        resolved, page = await run(
            state.manager.list_tables, connection, database, schema_name, limit, offset
        )
        return TableList(
            connection=connection,
            database=resolved,
            total=page.total,
            count=len(page.tables),
            offset=page.offset,
            tables=[
                TableInfo(schema_name=item.schema_name, name=item.name, kind=item.kind)
                for item in page.tables
            ],
            has_more=page.has_more,
            next_offset=page.next_offset,
        )

    @mcp.tool(title="Описание таблицы", annotations=_READ)
    async def db_describe_table(
        connection: str,
        table: str,
        ctx: Context[AppState],
        database: str | None = None,
        schema_name: str | None = None,
    ) -> TableDescription:
        """Колонки, первичный ключ и индексы одной таблицы.

        Args:
            connection: Имя подключения.
            table: Имя таблицы без схемы и без кавычек.
            database: База из списка подключения.
            schema_name: Схема PostgreSQL, если таблица не в единственной схеме.

        Returns:
            TableDescription: columns (name, data_type, nullable, default, primary_key) и indexes.
        """
        state = _need(ctx)
        details = await run(state.manager.describe_table, connection, database, table, schema_name)
        return TableDescription(
            connection=connection,
            database=details.database,
            schema_name=details.schema_name,
            table=details.table,
            columns=[
                ColumnInfo(
                    name=column.name,
                    data_type=column.data_type,
                    nullable=column.nullable,
                    default=column.default,
                    primary_key=column.primary_key,
                )
                for column in details.columns
            ],
            indexes=[
                IndexInfo(name=index.name, definition=index.definition, unique=index.unique)
                for index in details.indexes
            ],
        )

    @mcp.tool(title="Читающий SQL", annotations=_READ)
    async def db_query(
        connection: str,
        sql: str,
        ctx: Context[AppState],
        database: str | None = None,
        limit: int = DEFAULT_ROW_LIMIT,
    ) -> QueryResult:
        """Один читающий SQL, если у подключения есть allow: select.

        Подходят SELECT, WITH … SELECT, SHOW, DESCRIBE и EXPLAIN. Commit нет: соединение
        открыто только на чтение. INSERT, UPDATE, DELETE и DDL сюда нельзя — для них db_execute.
        Несколько операторов через ';' запрещены.

        Args:
            connection: Имя подключения.
            sql: Один оператор.
            database: База из списка подключения.
            limit: Сколько строк вернуть. Если строк больше, truncated=true.

        Returns:
            QueryResult: operation, columns, rows, row_count, truncated, note.
            Одноимённые колонки получают суффикс: id, id_2.
        """
        _bounds(limit, 0)
        _sql_len(sql)
        state = _need(ctx)
        result = await run(state.manager.run_sql, connection, database, sql, limit, "read")
        return _query_result(result)

    @mcp.tool(title="Запись или DDL", annotations=_WRITE)
    async def db_execute(
        connection: str,
        sql: str,
        ctx: Context[AppState],
        database: str | None = None,
        limit: int = DEFAULT_ROW_LIMIT,
    ) -> QueryResult:
        """Один изменяющий оператор, если все его операции есть в allow подключения.

        Каждый вызов — отдельная транзакция: успех фиксируется, ошибка откатывается.
        SELECT сюда нельзя. Несколько операторов через ';' нельзя, общей транзакции на
        несколько вызовов нет.

        Args:
            connection: Имя подключения.
            sql: Один INSERT, UPDATE, DELETE, TRUNCATE, DROP, CREATE или ALTER.
            database: База из списка подключения.
            limit: Сколько строк RETURNING показать. Сам оператор при этом выполняется целиком.

        Returns:
            QueryResult: operation, row_count, а для RETURNING ещё columns и rows.
        """
        _bounds(limit, 0)
        _sql_len(sql)
        state = _need(ctx)
        result = await run(state.manager.run_sql, connection, database, sql, limit, "write")
        return _query_result(result)

    @mcp.resource("db://connections")
    async def connections_resource() -> str:
        """Те же подключения, что у db_list_connections, без паролей."""
        payload = await run(connection_list)
        return json.dumps(payload.model_dump(), ensure_ascii=False)

    return mcp


def _need(ctx: Context[AppState]) -> AppState:
    current = ctx.request_context.lifespan_context
    if not isinstance(current, AppState):
        raise ToolError("Сервер ещё не запустился.")
    return current


def _bounds(limit: int, offset: int) -> None:
    if not 1 <= limit <= MAX_ROW_LIMIT:
        raise ToolError(f"limit должен быть от 1 до {MAX_ROW_LIMIT}.")
    if not 0 <= offset <= MAX_OFFSET:
        raise ToolError(f"offset должен быть от 0 до {MAX_OFFSET}.")


def _sql_len(sql: str) -> None:
    if not sql.strip():
        raise ToolError("Пустой SQL.")
    if len(sql) > SQL_MAX_CHARS:
        raise ToolError(f"SQL длиннее {SQL_MAX_CHARS} символов.")


def _query_result(result: Any) -> QueryResult:
    return QueryResult(
        connection=result.connection,
        database=result.database,
        operation=result.operation,
        columns=result.columns,
        rows=result.rows,
        row_count=result.row_count,
        truncated=result.truncated,
        note=result.note,
    )


def _connection_info(name: str, spec: ConnectionConfig) -> ConnectionInfo:
    ssh_via = None
    if spec.ssh is not None:
        ssh_via = f"{spec.ssh.user}@{spec.ssh.host}:{spec.ssh.port}"
    return ConnectionInfo(
        name=name,
        driver=spec.driver,
        host=spec.host,
        port=spec.port,
        databases=list(spec.databases),
        allow=list(spec.allow),
        ssh=spec.ssh is not None,
        ssh_via=ssh_via,
    )
