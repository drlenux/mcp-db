import json
from pathlib import Path

from mcp import Client
from mcp.server import MCPServer

from db_mcp.config import ConnectionConfig, load_yaml, parse_connection
from db_mcp.errors import VaultLocked
from db_mcp.server import create_server


def _write_settings(tmp_path: Path) -> Path:
    path = tmp_path / "settings.yaml"
    path.write_text(
        """
work:
  driver: sqlite
  database: app.db
  allow:
    - select
    - insert
    - update
    - delete
    - create
    - drop
ro:
  driver: sqlite
  database: app.db
  allow:
    - select
pair:
  driver: sqlite
  databases:
    - app.db
    - other.db
  allow:
    - select
    - create
""",
        encoding="utf-8",
    )
    return path


def _server(tmp_path: Path) -> MCPServer:
    connections = load_yaml(_write_settings(tmp_path))
    return create_server(lambda: connections)


async def test_passwords_are_not_listed() -> None:
    body = {
        "driver": "pgsql",
        "host": "db",
        "database": "app",
        "auth": {"user": "app", "password": "db-secret"},
        "ssh": {"host": "bastion", "user": "alex", "password": "ssh-secret"},
    }
    connections = {"prod": parse_connection("prod", body)}
    async with Client(create_server(lambda: connections)) as client:
        listed = await client.call_tool("db_list_connections", {})
        resource = await client.read_resource("db://connections")
    for blob in (json.dumps(listed.structured_content), str(resource)):
        assert "bastion" in blob
        assert "secret" not in blob


async def test_locked_vault_is_explained() -> None:
    def locked() -> dict[str, ConnectionConfig]:
        raise VaultLocked("заперто, откройте TUI")

    async with Client(create_server(locked)) as client:
        assert "откройте TUI" in await _error(client, "db_list_connections", {})
        query = {"connection": "x", "sql": "SELECT 1"}
        assert "откройте TUI" in await _error(client, "db_query", query)


async def test_sqlite_tools(tmp_path: Path) -> None:
    mcp = _server(tmp_path)
    async with Client(mcp) as client:
        tools = await client.list_tools()
        names = {tool.name for tool in tools.tools}
        assert names >= {
            "db_list_connections",
            "db_list_schemas",
            "db_list_tables",
            "db_describe_table",
            "db_query",
            "db_execute",
        }
        query = next(tool for tool in tools.tools if tool.name == "db_query")
        execute = next(tool for tool in tools.tools if tool.name == "db_execute")
        assert query.annotations is not None
        assert query.annotations.read_only_hint is True
        assert execute.annotations is not None
        assert execute.annotations.destructive_hint is True

        listed = await client.call_tool("db_list_connections", {})
        assert listed.is_error is False
        body = listed.structured_content
        assert body is not None
        blob = json.dumps(body)
        assert "work" in blob

        created = await client.call_tool(
            "db_execute",
            {
                "connection": "work",
                "sql": "CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT NOT NULL)",
            },
        )
        assert created.is_error is False, created.content

        inserted = await client.call_tool(
            "db_execute",
            {
                "connection": "work",
                "sql": "INSERT INTO items (id, name) VALUES (1, 'a'), (2, 'b'), (3, 'c')",
            },
        )
        assert inserted.is_error is False, inserted.content
        assert inserted.structured_content is not None
        assert inserted.structured_content["row_count"] == 3

        selected = await client.call_tool(
            "db_query",
            {"connection": "work", "sql": "SELECT id, name FROM items ORDER BY id", "limit": 2},
        )
        assert selected.is_error is False, selected.content
        payload = selected.structured_content
        assert payload is not None
        assert payload["truncated"] is True
        assert payload["rows"] == [
            {"id": 1, "name": "a"},
            {"id": 2, "name": "b"},
        ]
        assert "db_execute" in (
            await _error(
                client,
                "db_query",
                {
                    "connection": "work",
                    "sql": "DELETE FROM items",
                },
            )
        )

        denied = await _error(
            client,
            "db_execute",
            {"connection": "ro", "sql": "DROP TABLE items"},
        )
        assert "drop" in denied

        wrong_tool = await _error(
            client,
            "db_execute",
            {"connection": "work", "sql": "SELECT * FROM items"},
        )
        assert "db_query" in wrong_tool

        described = await client.call_tool(
            "db_describe_table",
            {"connection": "work", "table": "items"},
        )
        assert described.is_error is False, described.content
        columns = described.structured_content["columns"]
        assert columns[0]["name"] == "id"
        assert columns[0]["primary_key"] is True

        tables = await client.call_tool(
            "db_list_tables",
            {"connection": "work", "limit": 1, "offset": 0},
        )
        assert tables.structured_content["total"] >= 1
        assert (
            tables.structured_content["has_more"] is False
            or tables.structured_content["count"] == 1
        )

        schemas = await client.call_tool("db_list_schemas", {"connection": "work"})
        assert schemas.structured_content["schemas"] == ["main"]

        missing_db = await _error(client, "db_list_tables", {"connection": "pair"})
        assert "database" in missing_db

        await client.call_tool(
            "db_execute",
            {
                "connection": "work",
                "sql": "CREATE UNIQUE INDEX items_name ON items (name)",
            },
        )
        described_again = await client.call_tool(
            "db_describe_table",
            {"connection": "work", "table": "items"},
        )
        indexes = described_again.structured_content["indexes"]
        assert any(index["name"] == "items_name" and index["unique"] is True for index in indexes)


async def _error(client: Client, name: str, arguments: dict) -> str:
    result = await client.call_tool(name, arguments)
    assert result.is_error is True
    return result.content[0].text
