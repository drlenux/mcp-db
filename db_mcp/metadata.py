"""Служебные запросы к information_schema и sqlite_master. Имена идут только параметрами."""

from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection

from db_mcp.errors import DbError

_PG_SCHEMA = """
schema_name NOT IN ('pg_catalog', 'information_schema')
AND schema_name NOT LIKE 'pg_toast%'
AND schema_name NOT LIKE 'pg_temp%'
"""

# pg_class, а не information_schema: там нет материализованных представлений.
_PG_RELATIONS = """
FROM pg_catalog.pg_class AS c
JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f')
  AND n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND n.nspname NOT LIKE 'pg_toast%'
  AND n.nspname NOT LIKE 'pg_temp%'
  AND (
      has_table_privilege(c.oid, 'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')
      OR has_any_column_privilege(c.oid, 'SELECT, INSERT, UPDATE, REFERENCES')
  )
"""


@dataclass(frozen=True)
class TableRow:
    schema_name: str
    name: str
    kind: str


@dataclass(frozen=True)
class TablePage:
    total: int
    offset: int
    tables: list[TableRow]

    @property
    def has_more(self) -> bool:
        return self.offset + len(self.tables) < self.total

    @property
    def next_offset(self) -> int | None:
        if not self.has_more:
            return None
        return self.offset + len(self.tables)


@dataclass(frozen=True)
class ColumnRow:
    name: str
    data_type: str
    nullable: bool
    default: str | None
    primary_key: bool


@dataclass(frozen=True)
class IndexRow:
    name: str
    definition: str
    unique: bool


@dataclass(frozen=True)
class TableDetails:
    database: str
    schema_name: str
    table: str
    columns: list[ColumnRow]
    indexes: list[IndexRow]


def list_schemas(db: Connection, driver: str, database: str) -> list[str]:
    if driver == "sqlite":
        return ["main"]
    if driver in {"mysql", "mariadb"}:
        return [database]
    rows = db.execute(
        text(f"SELECT schema_name FROM information_schema.schemata WHERE {_PG_SCHEMA} ORDER BY 1")
    ).all()
    return [str(row[0]) for row in rows]


def list_tables(
    db: Connection,
    driver: str,
    database: str,
    schema_name: str | None,
    limit: int,
    offset: int,
) -> TablePage:
    if driver == "postgresql":
        return _postgres_tables(db, schema_name, limit, offset)
    if driver in {"mysql", "mariadb"}:
        _mysql_schema(database, schema_name)
        return _mysql_tables(db, database, limit, offset)
    if schema_name not in (None, "main"):
        raise DbError("У SQLite в этом сервере доступна только схема main.")
    return _sqlite_tables(db, limit, offset)


def describe_table(
    db: Connection,
    driver: str,
    database: str,
    table: str,
    schema_name: str | None,
) -> TableDetails:
    if driver == "postgresql":
        return _postgres_describe(db, database, table, schema_name)
    if driver in {"mysql", "mariadb"}:
        schema = _mysql_schema(database, schema_name)
        return _mysql_describe(db, database, table, schema)
    if schema_name not in (None, "main"):
        raise DbError("У SQLite в этом сервере доступна только схема main.")
    return _sqlite_describe(db, database, table)


def _mysql_schema(database: str, schema_name: str | None) -> str:
    if schema_name is not None and schema_name != database:
        raise DbError(
            f"Для MySQL схема совпадает с базой. Сейчас открыта {database}. "
            f"Чтобы смотреть {schema_name}, передайте database={schema_name!r}, "
            "если эта база есть у подключения."
        )
    return database


def _postgres_tables(db: Connection, schema_name: str | None, limit: int, offset: int) -> TablePage:
    source = _PG_RELATIONS
    params: dict[str, Any] = {"limit": limit, "offset": offset}
    if schema_name is not None:
        source += " AND n.nspname = :schema_name"
        params["schema_name"] = schema_name
    total = _count(db, f"SELECT COUNT(*) {source}", params)
    rows = db.execute(
        text(
            "SELECT n.nspname, c.relname, "
            "CASE WHEN c.relkind IN ('v', 'm') THEN 'VIEW' ELSE 'TABLE' END "
            f"{source} ORDER BY n.nspname, c.relname LIMIT :limit OFFSET :offset"
        ),
        params,
    ).all()
    return TablePage(total=total, offset=offset, tables=[_table_row(row) for row in rows])


def _mysql_tables(db: Connection, database: str, limit: int, offset: int) -> TablePage:
    params: dict[str, Any] = {
        "schema_name": database,
        "limit": limit,
        "offset": offset,
    }
    where = "table_schema = :schema_name"
    total = _count(db, f"SELECT COUNT(*) FROM information_schema.tables WHERE {where}", params)
    rows = db.execute(
        text(
            "SELECT table_schema, table_name, table_type "
            f"FROM information_schema.tables WHERE {where} "
            "ORDER BY table_name LIMIT :limit OFFSET :offset"
        ),
        params,
    ).all()
    return TablePage(total=total, offset=offset, tables=[_table_row(row) for row in rows])


def _sqlite_tables(db: Connection, limit: int, offset: int) -> TablePage:
    where = "type IN ('table', 'view') AND name NOT LIKE 'sqlite_%'"
    params = {"limit": limit, "offset": offset}
    total = _count(db, f"SELECT COUNT(*) FROM sqlite_master WHERE {where}", params)
    rows = db.execute(
        text(
            "SELECT 'main', name, type FROM sqlite_master "
            f"WHERE {where} ORDER BY name LIMIT :limit OFFSET :offset"
        ),
        params,
    ).all()
    return TablePage(total=total, offset=offset, tables=[_table_row(row) for row in rows])


def _table_row(row: Any) -> TableRow:
    kind = "view" if "VIEW" in str(row[2]).upper() else "table"
    return TableRow(schema_name=str(row[0]), name=str(row[1]), kind=kind)


def _count(db: Connection, sql: str, params: dict[str, Any]) -> int:
    value = db.execute(text(sql), params).scalar_one()
    return int(value or 0)


def _postgres_describe(
    db: Connection, database: str, table: str, schema_name: str | None
) -> TableDetails:
    schema = schema_name or _postgres_schema_for_table(db, table)
    columns = [
        ColumnRow(
            name=str(row.column_name),
            data_type=str(row.data_type),
            nullable=not row.not_null,
            default=None if row.column_default is None else str(row.column_default),
            primary_key=bool(row.is_pk),
        )
        for row in db.execute(
            text(
                """
                SELECT
                    a.attname AS column_name,
                    pg_catalog.format_type(a.atttypid, a.atttypmod) AS data_type,
                    a.attnotnull AS not_null,
                    pg_catalog.pg_get_expr(d.adbin, d.adrelid) AS column_default,
                    EXISTS (
                        SELECT 1 FROM pg_catalog.pg_index AS i
                        WHERE i.indrelid = c.oid AND i.indisprimary AND a.attnum = ANY (i.indkey)
                    ) AS is_pk
                FROM pg_catalog.pg_attribute AS a
                JOIN pg_catalog.pg_class AS c ON c.oid = a.attrelid
                JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
                LEFT JOIN pg_catalog.pg_attrdef AS d
                  ON d.adrelid = a.attrelid AND d.adnum = a.attnum
                WHERE n.nspname = :schema_name AND c.relname = :table_name
                  AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
                  AND a.attnum > 0 AND NOT a.attisdropped
                ORDER BY a.attnum
                """
            ),
            {"schema_name": schema, "table_name": table},
        ).all()
    ]
    _ensure_columns(columns, schema, table)
    indexes = [
        IndexRow(
            name=str(row.indexname),
            definition=str(row.indexdef),
            unique=str(row.indexdef).upper().startswith("CREATE UNIQUE"),
        )
        for row in db.execute(
            text(
                """
                SELECT indexname, indexdef
                FROM pg_indexes
                WHERE schemaname = :schema_name AND tablename = :table_name
                ORDER BY indexname
                """
            ),
            {"schema_name": schema, "table_name": table},
        ).all()
    ]
    return TableDetails(
        database=database, schema_name=schema, table=table, columns=columns, indexes=indexes
    )


def _postgres_schema_for_table(db: Connection, table: str) -> str:
    rows = db.execute(
        text(
            f"""
            SELECT n.nspname {_PG_RELATIONS} AND c.relname = :table_name
            ORDER BY CASE WHEN n.nspname = 'public' THEN 0 ELSE 1 END, n.nspname
            """
        ),
        {"table_name": table},
    ).all()
    if not rows:
        raise DbError(
            f"Таблица {table!r} не найдена. Вызовите db_list_tables и возьмите имя оттуда."
        )
    if len(rows) > 1:
        names = ", ".join(str(row[0]) for row in rows)
        raise DbError(f"Таблица {table} есть в нескольких схемах: {names}. Передайте schema_name.")
    return str(rows[0][0])


# MySQL 8 отдаёт имена колонок information_schema заглавными, поэтому везде нужен AS.
def _mysql_describe(db: Connection, database: str, table: str, schema: str) -> TableDetails:
    columns = [
        ColumnRow(
            name=str(row.column_name),
            data_type=str(row.column_type),
            nullable=str(row.is_nullable).upper() == "YES",
            default=None if row.column_default is None else str(row.column_default),
            primary_key=str(row.column_key).upper() == "PRI",
        )
        for row in db.execute(
            text(
                """
                SELECT column_name AS column_name,
                       column_type AS column_type,
                       is_nullable AS is_nullable,
                       column_default AS column_default,
                       column_key AS column_key
                FROM information_schema.columns
                WHERE table_schema = :schema_name AND table_name = :table_name
                ORDER BY ordinal_position
                """
            ),
            {"schema_name": schema, "table_name": table},
        ).all()
    ]
    _ensure_columns(columns, schema, table)
    indexes = [
        IndexRow(
            name=str(row.index_name),
            definition=str(row.column_list or ""),
            unique=int(row.non_unique) == 0,
        )
        for row in db.execute(
            text(
                """
                SELECT index_name AS index_name,
                       non_unique AS non_unique,
                       GROUP_CONCAT(column_name ORDER BY seq_in_index SEPARATOR ', ') AS column_list
                FROM information_schema.statistics
                WHERE table_schema = :schema_name AND table_name = :table_name
                GROUP BY index_name, non_unique
                ORDER BY index_name
                """
            ),
            {"schema_name": schema, "table_name": table},
        ).all()
    ]
    return TableDetails(
        database=database, schema_name=schema, table=table, columns=columns, indexes=indexes
    )


def _sqlite_describe(db: Connection, database: str, table: str) -> TableDetails:
    columns = [
        ColumnRow(
            name=str(row.name),
            data_type=str(row.type or ""),
            nullable=int(row.is_notnull) == 0,
            default=None if row.dflt_value is None else str(row.dflt_value),
            primary_key=int(row.pk) > 0,
        )
        for row in db.execute(
            text(
                """
                SELECT name, type, [notnull] AS is_notnull, dflt_value, pk
                FROM pragma_table_info(:table_name)
                ORDER BY cid
                """
            ),
            {"table_name": table},
        ).all()
    ]
    _ensure_columns(columns, "main", table)
    indexes: list[IndexRow] = []
    for row in db.execute(
        text("SELECT name, [unique] AS is_unique FROM pragma_index_list(:table_name)"),
        {"table_name": table},
    ).all():
        parts = db.execute(
            text("SELECT name FROM pragma_index_info(:index_name) ORDER BY seqno"),
            {"index_name": row.name},
        ).all()
        indexes.append(
            IndexRow(
                name=str(row.name),
                definition=", ".join(str(part.name) for part in parts if part.name is not None),
                unique=int(row.is_unique) == 1,
            )
        )
    return TableDetails(
        database=database, schema_name="main", table=table, columns=columns, indexes=indexes
    )


def _ensure_columns(columns: list[ColumnRow], schema_name: str, table: str) -> None:
    if columns:
        return
    raise DbError(
        f"Таблица {schema_name}.{table} не найдена. "
        "Вызовите db_list_tables и передайте имя из ответа."
    )
