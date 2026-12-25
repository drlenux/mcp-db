"""Проверка собранного бинарника: python packaging/smoke.py dist/db-mcp.

PyInstaller не видит динамических импортов, и сборка без нужного модуля проходит молча.
Поэтому запускаем TUI, процесс с ключом, MCP-сервер и каждый драйвер.
"""

import asyncio
import base64
import os
import pty
import select
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from mcp import Client
from mcp.client.stdio import StdioServerParameters, stdio_client

from db_mcp import agent
from db_mcp.config import parse_connection
from db_mcp.home import Home
from db_mcp.vault import Vault


def check_tui(binary: str, home: Home) -> None:
    master, slave = pty.openpty()
    env = {**os.environ, "TERM": "xterm-256color"}
    process = subprocess.Popen(
        [binary, "tui", "--home", str(home.root)],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        env=env,
        start_new_session=True,
    )
    seen = b""
    deadline = time.monotonic() + 30
    try:
        while "Новое хранилище".encode() not in seen:
            assert time.monotonic() < deadline, f"TUI не открылся: {seen[-2000:]!r}"
            if select.select([master], [], [], 0.5)[0]:
                seen += os.read(master, 65536)
    finally:
        process.terminate()
        os.close(slave)
        os.close(master)
        process.wait(timeout=10)


async def check_server(binary: str, home: Home) -> None:
    server = StdioServerParameters(command=binary, args=["--home", str(home.root)])
    async with Client(stdio_client(server)) as client:

        async def call(tool: str, connection: str, sql: str) -> str:
            result = await client.call_tool(tool, {"connection": connection, "sql": sql})
            return result.content[0].text

        assert '"create"' in await call("db_execute", "file", "CREATE TABLE t (id INTEGER)")
        assert '"n": 0' in await call("db_query", "file", "SELECT COUNT(*) AS n FROM t")
        # Порт закрыт: отказ соединения значит, что драйвер и диалект SQL на месте.
        assert "psycopg" in await call("db_query", "pg", "SELECT 1")
        assert "pymysql" in await call("db_query", "mysql", "SELECT 1")
        assert "known_hosts" in await call("db_query", "ssh", "SELECT 1")


def main() -> None:
    binary = str(Path(sys.argv[1]).resolve())
    # Короткий путь: длина пути к unix-сокету ограничена.
    root = Path(tempfile.mkdtemp(prefix="dbmcp", dir="/tmp"))
    home = Home.open(root)
    try:
        check_tui(binary, home)

        closed = {"host": "127.0.0.1", "port": 1, "database": "x", "auth": {"user": "x"}}
        bastion = {"host": "bastion.invalid", "user": "x", "password": "x"}
        bodies = {
            "file": {
                "driver": "sqlite",
                "database": str(root / "a.db"),
                "allow": ["select", "create"],
            },
            "pg": {"driver": "pgsql", **closed},
            "mysql": {"driver": "mysql", **closed},
            "ssh": {"driver": "pgsql", **closed, "ssh": bastion},
        }
        vault = Vault(home.vault)
        key = vault.create("smoke-test-password")
        vault.put_all(key, {name: parse_connection(name, body) for name, body in bodies.items()})

        # Так же бинарник запускает сам себя из TUI.
        holder = subprocess.Popen(
            [binary, "-m", "db_mcp", "agent", "--home", str(home.root)], stdin=subprocess.PIPE
        )
        assert holder.stdin is not None
        holder.stdin.write(base64.b64encode(key))
        holder.stdin.close()
        deadline = time.monotonic() + 30
        while agent.get_key(home) != key:
            assert time.monotonic() < deadline, "процесс с ключом не запустился"
            time.sleep(0.1)

        asyncio.run(check_server(binary, home))
        subprocess.run([binary, "lock", "--home", str(home.root)], check=True)
        assert holder.wait(timeout=10) == 0
    finally:
        agent.lock(home)
        shutil.rmtree(root)
    print("Бинарник исправен.")


if __name__ == "__main__":
    main()
