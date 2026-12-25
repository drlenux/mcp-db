"""Один SQL-оператор и только те операции, которые есть в allow подключения.

Это первый рубеж. Второй — транзакция READ ONLY в manager.py, третий — права роли в самой базе.
"""

import logging
import re
from dataclasses import dataclass
from typing import Literal

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.tokens import Token, TokenType

from db_mcp.config import ALLOWED_OPERATIONS
from db_mcp.errors import SqlNotAllowed

# EXPLAIN sqlglot пишет в лог целиком. На stdio этого быть не должно.
logging.getLogger("sqlglot").setLevel(logging.ERROR)

_DIALECT = {
    "postgresql": "postgres",
    "mysql": "mysql",
    "mariadb": "mysql",
    "sqlite": "sqlite",
}

_READ_COMMANDS = frozenset({"SHOW", "DESCRIBE", "DESC"})
_EXPLAIN_OPTIONS = re.compile(
    r"\s*(?:\((?P<list>[^()]*)\)"
    r"|(?P<word>(?:ANALY[ZS]E|VERBOSE|EXTENDED|PARTITIONS|QUERY\s+PLAN|FORMAT\s*=\s*\w+)\b))",
    re.IGNORECASE,
)
_ANALYZE = re.compile(r"\bANALY[ZS]E\b", re.IGNORECASE)

_BANNED_PREFIXES = ("pg_read_", "pg_ls_", "dblink", "lo_")
_BANNED_FUNCTIONS = frozenset(
    {
        # файлы сервера
        "pg_stat_file",
        "pg_logfile_rotate",
        "load_file",
        "load_extension",
        # выполняют SQL из строки, мимо этой проверки
        "query_to_xml",
        "query_to_xmlschema",
        "query_to_xml_and_xmlschema",
        # меняют состояние сервера или сессии, откат этого не отменяет
        "pg_terminate_backend",
        "pg_cancel_backend",
        "pg_reload_conf",
        "set_config",
    }
)

_WRITE_NODES: tuple[tuple[type[exp.Expression], str], ...] = (
    (exp.Insert, "insert"),
    (exp.Update, "update"),
    (exp.Delete, "delete"),
    (exp.TruncateTable, "truncate"),
    (exp.Drop, "drop"),
    (exp.Create, "create"),
    (exp.Alter, "alter"),
    (exp.Into, "create"),
)

Mode = Literal["read", "write"]


@dataclass(frozen=True)
class CheckedSql:
    operation: str
    # Обычный SELECT можно читать серверным курсором, SHOW и EXPLAIN нельзя.
    streamable: bool


def check_sql(sql: str, *, driver: str, allow: set[str], mode: Mode) -> CheckedSql:
    """Вернуть главную операцию оператора (select, insert, ...) или отказать."""
    dialect = _DIALECT.get(driver)
    if dialect is None:
        raise SqlNotAllowed(f"Драйвер {driver!r} не поддерживается.")
    unknown_allow = sorted(set(allow) - ALLOWED_OPERATIONS)
    if unknown_allow:
        raise SqlNotAllowed(f"В allow есть неизвестные операции: {', '.join(unknown_allow)}.")

    tree = _parse_one(sql, dialect)
    operation, required = _classify(tree, dialect)
    allowed = ", ".join(sorted(allow)) or "ничего"

    if mode == "read" and required != {"select"}:
        found = ", ".join(sorted(required - {"select"}))
        raise SqlNotAllowed(
            f"db_query выполняет только чтение, а в запросе есть {found}. "
            f"Для изменения данных используйте db_execute, если операция есть в allow ({allowed})."
        )
    if mode == "write" and required == {"select"}:
        raise SqlNotAllowed("Это чтение. Используйте db_query.")
    missing = sorted(required - set(allow))
    if missing:
        raise SqlNotAllowed(
            f"Операция {', '.join(missing)} запрещена для этого подключения. Разрешено: {allowed}."
        )
    return CheckedSql(operation=operation, streamable=isinstance(tree, exp.Query))


def _parse_one(sql: str, dialect: str) -> exp.Expression:
    text = sql.strip()
    if not text:
        raise SqlNotAllowed("Пустой SQL.")
    try:
        _reject_tokens(sqlglot.tokenize(text, read=dialect), dialect)
        trees = [tree for tree in sqlglot.parse(text, read=dialect) if tree is not None]
    except SqlglotError as exc:
        detail = str(exc).splitlines()[0][:500]
        raise SqlNotAllowed(
            f"SQL не разобран ({dialect}). Оставьте один оператор. {detail}"
        ) from exc
    if not trees:
        raise SqlNotAllowed("Пустой SQL.")
    if len(trees) > 1:
        raise SqlNotAllowed(
            "Разрешён ровно один SQL-оператор. "
            "Несколько команд через ';' нельзя: так запись обходит allow."
        )
    return trees[0]


def _reject_tokens(tokens: list[Token], dialect: str) -> None:
    previous = ""
    for token in tokens:
        if dialect == "mysql" and any(
            comment.startswith(("!", "M!")) for comment in token.comments
        ):
            raise SqlNotAllowed("Комментарии /*! ... */ запрещены: MySQL выполняет их как код.")
        word = "" if token.token_type == TokenType.STRING else token.text.upper()
        if previous == "INTO" and word in {"OUTFILE", "DUMPFILE"}:
            raise SqlNotAllowed("INTO OUTFILE и INTO DUMPFILE запрещены.")
        if previous == "LOAD" and word == "DATA":
            raise SqlNotAllowed("LOAD DATA запрещён.")
        previous = word


def _classify(tree: exp.Expression, dialect: str) -> tuple[str, set[str]]:
    """Главная операция и все операции, которые оператор выполнит, включая вложенные в CTE."""
    if isinstance(tree, exp.Command):
        return _classify_command(tree, dialect)
    if isinstance(tree, exp.Copy):
        raise SqlNotAllowed("COPY запрещён: он читает и пишет файлы сервера.")
    if isinstance(tree, exp.Attach):
        raise SqlNotAllowed("ATTACH запрещён: он подключает другой файл базы.")

    _reject_banned_functions(tree)

    if isinstance(tree, exp.Describe):
        # EXPLAIN без ANALYZE только строит план и ничего не меняет.
        if "ANALY" in str(tree.args.get("style") or "").upper():
            return "select", _nested_operations(tree) | {"select"}
        return "select", {"select"}
    if isinstance(tree, exp.Show):
        return "select", {"select"}

    nested = _nested_operations(tree)
    if isinstance(tree, exp.Merge):
        return "merge", nested
    for cls, operation in _WRITE_NODES:
        if isinstance(tree, cls):
            return operation, nested
    if isinstance(tree, (exp.Query, exp.Values)):
        if tree.args.get("into") is not None:
            return "create", nested
        return "select", nested | {"select"}
    raise SqlNotAllowed(
        f"Оператор {type(tree).__name__} не поддерживается. "
        "Нужен один SELECT, SHOW, DESCRIBE, EXPLAIN или запись из allow."
    )


def _classify_command(tree: exp.Command, dialect: str) -> tuple[str, set[str]]:
    command = str(tree.this or "").strip().upper()
    if command in _READ_COMMANDS:
        return "select", {"select"}
    if command != "EXPLAIN":
        raise SqlNotAllowed(
            f"Команда {command or 'без имени'} запрещена. Доступны операции из allow: "
            f"{', '.join(sorted(ALLOWED_OPERATIONS))}."
        )
    # sqlglot не разбирает EXPLAIN: снимаем параметры и проверяем сам запрос.
    body = tree.text("expression")
    analyze = False
    while match := _EXPLAIN_OPTIONS.match(body):
        # EXPLAIN (SELECT ...) — это уже запрос в скобках, а не параметры.
        if re.match(r"\s*(select|with|values|table)\b", match["list"] or "", re.IGNORECASE):
            break
        analyze = analyze or bool(_ANALYZE.search(match[0]))
        body = body[match.end() :]
    inner = _parse_one(body, dialect)
    _, required = _classify(inner, dialect)
    return "select", (required | {"select"}) if analyze else {"select"}


def _nested_operations(tree: exp.Expression) -> set[str]:
    found: set[str] = set()
    for node in tree.walk():
        # DROP COLUMN внутри ALTER TABLE — часть alter, а не отдельный drop.
        if isinstance(node, exp.Drop) and node.find_ancestor(exp.Alter):
            continue
        for cls, operation in _WRITE_NODES:
            if isinstance(node, cls):
                found.add(operation)
        if isinstance(node, exp.Insert) and node.args.get("alternative") == "REPLACE":
            found.add("delete")
        if isinstance(node, exp.OnConflict) and (
            node.args.get("duplicate") or "UPDATE" in node.text("action").upper()
        ):
            found.add("update")
        if isinstance(node, exp.When):
            action = node.args.get("then")
            if isinstance(action, exp.Var) and action.name.upper() == "DELETE":
                found.add("delete")
    return found


def _reject_banned_functions(tree: exp.Expression) -> None:
    for node in tree.find_all(exp.Func):
        name = (node.name if isinstance(node, exp.Anonymous) else node.sql_name()).lower()
        if name in _BANNED_FUNCTIONS or name.startswith(_BANNED_PREFIXES):
            raise SqlNotAllowed(
                f"Функция {name} запрещена: она обращается к файлам или другим соединениям "
                "сервера, выполняет SQL из строки либо меняет состояние сервера."
            )
