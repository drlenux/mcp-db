"""Прописывает db-mcp в конфиг выбранного клиента, не трогая остальные серверы."""

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

SERVER_NAME = "db"
CLIENTS = ("cursor", "codex", "claude")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Прописать db-mcp в Cursor, Codex или Claude")
    parser.add_argument("--command", type=Path, required=True)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--client", choices=[*CLIENTS, "all"])
    parser.add_argument("--cursor-config", type=Path)
    parser.add_argument("--project-cursor-config", type=Path)
    args = parser.parse_args(argv)

    command = args.command.expanduser().resolve()
    if not command.is_file():
        raise SystemExit(f"Нет бинарника {command}. Сначала выполните make sync.")

    # Где хранилище, сервер знает сам, а пароль в конфиг клиента не пишем.
    server_args: list[str] = []
    for client in selected_clients(args.client):
        if client == "cursor":
            setup_cursor(
                command,
                server_args,
                args.cursor_config or Path.home() / ".cursor" / "mcp.json",
                args.project_cursor_config or args.root / ".cursor" / "mcp.json",
            )
        elif client == "codex":
            setup_stdio_cli("codex", command, server_args, scope_args=[])
        else:
            setup_stdio_cli(
                "claude",
                command,
                server_args,
                scope_args=["--scope", "user"],
                remove_scope=["-s", "user"],
            )


def selected_clients(explicit: str | None) -> list[str]:
    if explicit == "all":
        return list(CLIENTS)
    if explicit:
        return [explicit]
    if not sys.stdin.isatty():
        raise SystemExit("Укажите CLIENT=cursor, CLIENT=codex, CLIENT=claude или CLIENT=all")
    print("Куда прописать db-mcp?")
    for index, name in enumerate(CLIENTS, start=1):
        print(f"  {index}) {name}")
    print(f"  {len(CLIENTS) + 1}) все")
    answer = input("Номер или имя: ").strip().lower()
    if answer in {"4", "all", "все"}:
        return list(CLIENTS)
    if answer.isdigit():
        index = int(answer) - 1
        if 0 <= index < len(CLIENTS):
            return [CLIENTS[index]]
    if answer in CLIENTS:
        return [answer]
    raise SystemExit("Нет такого варианта. Пример: make setup CLIENT=cursor")


def setup_cursor(command: Path, args: list[str], user_path: Path, project_path: Path) -> None:
    write_mcp_json(user_path, command, args)
    write_mcp_json(project_path, command, args)
    print(f"Cursor: {user_path}")
    print(f"Cursor (этот проект): {project_path}")
    print("Перезапустите MCP в Cursor. Одинаковое имя db: проектный файл перекрывает глобальный.")


def write_mcp_json(path: Path, command: Path, args: list[str]) -> None:
    data: dict[str, object] = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise SystemExit(f"{path} не разобран как JSON: {exc}") from exc
        if not isinstance(loaded, dict):
            raise SystemExit(f"{path} должен быть JSON-объектом")
        data = loaded
    servers = data.get("mcpServers")
    if servers is None:
        servers = {}
    if not isinstance(servers, dict):
        raise SystemExit(f"{path}: mcpServers должен быть объектом")
    servers[SERVER_NAME] = {"command": str(command), "args": args}
    data["mcpServers"] = servers
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def setup_stdio_cli(
    program: str,
    command: Path,
    args: list[str],
    *,
    scope_args: list[str],
    remove_scope: list[str] | None = None,
) -> None:
    binary = shutil.which(program)
    if binary is None:
        raise SystemExit(f"Не найден `{program}` в PATH.")
    remove = [binary, "mcp", "remove", *(remove_scope or []), SERVER_NAME]
    subprocess.run(remove, check=False, capture_output=True, text=True)
    added = subprocess.run(
        [binary, "mcp", "add", *scope_args, SERVER_NAME, "--", str(command), *args],
        check=False,
    )
    if added.returncode != 0:
        raise SystemExit(added.returncode)
    if program == "claude":
        where = "пользовательский конфиг, все проекты"
    else:
        where = "~/.codex/config.toml"
    print(f"{program}: сервер {SERVER_NAME} записан ({where}). Откройте новый сеанс клиента.")


if __name__ == "__main__":
    main()
