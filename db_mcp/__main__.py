"""Точка входа: MCP-сервер, TUI, импорт settings.yaml и блокировка хранилища."""

import argparse
import base64
import getpass
import logging
import sys
from pathlib import Path

from db_mcp import agent
from db_mcp.config import load_yaml
from db_mcp.errors import UserFacingError
from db_mcp.home import Home
from db_mcp.server import create_server
from db_mcp.vault import Vault


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="MCP-сервер для баз из зашифрованного хранилища")
    parser.add_argument("--home", type=Path, help="Каталог данных (MCP_DB_HOME, ~/.db-mcp)")
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default="stdio",
        help="stdio для локального клиента, streamable-http для клиента по HTTP",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    # Остался в уже записанных конфигах клиентов. Без него сервер у них не запустится.
    parser.add_argument("--settings", help=argparse.SUPPRESS)
    commands = parser.add_subparsers(dest="command", title="команды (без команды — MCP-сервер)")
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--home", type=Path, default=argparse.SUPPRESS)
    commands.add_parser("tui", parents=[shared], help="подключения, статус и журнал")
    commands.add_parser("lock", parents=[shared], help="запереть хранилище")
    importer = commands.add_parser("import", parents=[shared], help="перенести settings.yaml")
    importer.add_argument("file", type=Path)
    commands.add_parser("agent", parents=[shared])
    args = parser.parse_args(argv)

    try:
        home = Home.open(args.home)
        home.start_logging()
        if args.command == "tui":
            from db_mcp.tui import DbMcpApp

            DbMcpApp(home).run()
        elif args.command == "lock":
            print("Хранилище заперто." if agent.lock(home) else "Хранилище и так заперто.")
        elif args.command == "import":
            _import(home, args.file)
        elif args.command == "agent":
            agent.serve(home, base64.b64decode(sys.stdin.buffer.read()))
        else:
            _serve(home, args)
    except UserFacingError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(2) from exc


def _serve(home: Home, args: argparse.Namespace) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(name)s %(levelname)s %(message)s",
        stream=sys.stderr,
    )
    for noisy in ("sqlalchemy.engine", "paramiko", "sshtunnel"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    if args.settings:
        logging.getLogger("db_mcp").warning(
            "--settings больше не используется: подключения берутся из %s", home.vault
        )
    server = create_server(lambda: agent.load_connections(home))
    with home.registered(args.transport):
        if args.transport == "stdio":
            server.run(transport="stdio")
        else:
            server.run(transport="streamable-http", host=args.host, port=args.port)


def _import(home: Home, file: Path) -> None:
    connections = load_yaml(file)
    vault = Vault(home.vault)
    if vault.exists:
        key = vault.unlock(getpass.getpass("Мастер-пароль: "))
        clash = sorted(set(vault.load(key)) & set(connections))
        if clash:
            raise UserFacingError(
                f"Уже есть в хранилище: {', '.join(clash)}. Удалите их в TUI и повторите."
            )
    else:
        password = getpass.getpass("Новый мастер-пароль: ")
        if getpass.getpass("Ещё раз: ") != password:
            raise UserFacingError("Пароли не совпали.")
        key = vault.create(password)
    vault.put_all(key, connections)
    print(f"Перенесено: {', '.join(connections)}.")
    print(f"В {file} пароли остались открытым текстом. Проверьте подключения и удалите файл.")


if __name__ == "__main__":
    main()
