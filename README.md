# db-mcp

**English** | [Українська](README.uk.md) | [Русский](README.ru.md)

A Python MCP server for PostgreSQL, MySQL, MariaDB and SQLite. Connections are kept in an encrypted vault, and you enter the master password yourself in a TUI. Runs on macOS and Linux.

The TUI, tool descriptions and error messages are currently in Russian.

## Installation

```bash
cd mcp-db
make sync     # needs uv
make tui      # the first run asks you to choose a master password
```

To move an existing `settings.yaml` into the vault, run `make import FILE=settings.yaml`. Check the connections, then delete the file: its passwords are in plain text.

## TUI

Run `make tui` or `.venv/bin/db-mcp tui`. Keys: `a` add, `e` edit, `d` delete, `t` test the connection, `l` lock, `q` quit.

- **Подключения (Connections)**: the list of connections and their test results.
- **Статус (Status)**: whether the vault is unlocked and which MCP servers are running.
- **Журнал (Log)**: operations from all servers, with timings and errors. SQL text and data are never logged.

Changes apply from the next query, with no need to restart the client.

## How passwords are stored

- Everything lives in `~/.db-mcp` (use `--home` or `MCP_DB_HOME` to change it). The vault, `vault.db`, is a SQLite file in which every record, including the connection name, is encrypted with AES-256-GCM. The key is derived from the master password with scrypt.
- The MCP server is started by the client and has no terminal to ask for a password. So once you enter it, a background process keeps the key in memory, much like `ssh-agent`. It keeps running after you quit the TUI, until you press `l`, run `make lock` or reboot.
- While the vault is locked, the tools reply with a request to open the TUI. The model never sees the password.
- A forgotten master password cannot be recovered.
- While the vault is unlocked, any process running as your user can read the key, including an agent with terminal access. Only the permissions of the database role itself protect against that.

The SSH server must be listed in `~/.ssh/known_hosts`: connect to it manually once.

## Running

```bash
make run     # stdio, the same process that clients start
make http    # http://127.0.0.1:8000/mcp, no authentication
make help
```

## Clients

`make setup` asks where to register the `db` server. To skip the question:

```bash
make cursor
make codex
make claude
make setup CLIENT=all
```

For Cursor, it writes `~/.cursor/mcp.json` and this project's `.cursor/mcp.json`, leaving other servers in those files alone. For Codex, it runs `codex mcp add` (`~/.codex/config.toml`). For Claude Code, it runs `claude mcp add --scope user`, which makes the server available in all projects. Start a new client session afterwards.

## Tools

| Tool | What it does |
| --- | --- |
| `db_list_connections` | Connection names, databases and `allow`. No passwords. |
| `db_list_schemas` | PostgreSQL schemas. For MySQL this is the database itself, for SQLite it is `main`. |
| `db_list_tables` | Tables and views, with `limit` / `offset`. |
| `db_describe_table` | Columns, primary key and indexes. |
| `db_query` | A single `SELECT` / `SHOW` / `DESCRIBE` / `EXPLAIN`, if the connection has `allow: select`. Never commits. |
| `db_execute` | A single `INSERT` / `UPDATE` / `DELETE` / `TRUNCATE` / `DROP` / `CREATE` / `ALTER`, if that operation is in `allow`. |

Multiple statements separated by `;` are rejected, as are `COPY`, `ATTACH`, `INTO OUTFILE` and functions such as `pg_read_file`. Each `db_execute` call is a separate transaction.

`allow` is checked against the whole statement: an `INSERT` with a `DELETE` inside a CTE, or with `ON CONFLICT DO UPDATE`, needs both operations. `db_query` also opens a read-only transaction. `allow` does not replace database permissions: `create` lets the client define a function containing any code, so use a least-privilege role for databases that matter.

## License

[MIT](LICENSE)
