"""Держит ключ хранилища в памяти, как ssh-agent.

MCP-сервер запускает клиент, терминала у него нет, и спросить пароль он не может.
Поэтому пользователь вводит пароль в TUI, а серверы берут ключ из unix-сокета.
Сокет лежит в каталоге 0700: доступ к нему есть только у процессов того же пользователя.
"""

import base64
import contextlib
import json
import logging
import os
import resource
import socket
import subprocess
import sys
import time

from db_mcp.config import ConnectionConfig
from db_mcp.errors import VaultError, VaultLocked
from db_mcp.home import Home
from db_mcp.vault import Vault

logger = logging.getLogger("db_mcp")

_TIMEOUT = 2.0
_START_TIMEOUT = 10.0

LOCKED_MESSAGE = (
    "Хранилище подключений заперто. Попросите пользователя выполнить в своём терминале "
    "`db-mcp tui` (или `make tui` в каталоге проекта) и ввести мастер-пароль, затем повторите "
    "вызов. Пароль в чат не запрашивайте."
)


def get_key(home: Home) -> bytes | None:
    answer = _ask(home, "get")
    return base64.b64decode(answer["key"]) if answer else None


def lock(home: Home) -> bool:
    """Остановить процесс с ключом. False, если он и так не запущен."""
    if _ask(home, "lock") is None:
        return False
    deadline = time.monotonic() + _TIMEOUT
    while _ask(home, "get") is not None and time.monotonic() < deadline:
        time.sleep(0.02)
    return True


def unlock(home: Home, key: bytes) -> None:
    """Запустить фоновый процесс, который отдаёт ключ до команды lock."""
    lock(home)
    process = subprocess.Popen(
        [sys.executable, "-m", "db_mcp", "agent", "--home", str(home.root)],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        # Своя сессия: закрытие терминала с TUI не должно запирать хранилище.
        start_new_session=True,
        cwd="/",
    )
    assert process.stdin is not None
    # Через stdin, а не аргументом: аргументы видны в ps.
    with contextlib.suppress(BrokenPipeError):
        process.stdin.write(base64.b64encode(key))
        process.stdin.close()
    deadline = time.monotonic() + _START_TIMEOUT
    while time.monotonic() < deadline:
        if get_key(home) == key:
            return
        if process.poll() is not None:
            break
        time.sleep(0.05)
    raise VaultError(f"Процесс с ключом не запустился. Подробности в журнале {home.log}.")


def load_connections(home: Home) -> dict[str, ConnectionConfig]:
    """Источник подключений для MCP-сервера."""
    key = get_key(home)
    vault = Vault(home.vault)
    if key is None or not vault.exists or not vault.accepts(key):
        raise VaultLocked(LOCKED_MESSAGE)
    return vault.load(key)


def serve(home: Home, key: bytes) -> None:
    """Цикл фонового процесса. Возвращается после команды lock."""
    # Ключ не должен попасть в дамп памяти при падении.
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    answer = json.dumps({"key": base64.b64encode(key).decode()}).encode() + b"\n"
    listener = socket.socket(socket.AF_UNIX)
    # Старого процесса уже нет (unlock его остановил), мог остаться только файл.
    home.socket.unlink(missing_ok=True)
    old_umask = os.umask(0o177)
    try:
        listener.bind(str(home.socket))
    except OSError as exc:
        logger.error("Сокет %s не открылся: %s", home.socket, exc)
        raise SystemExit(1) from exc
    finally:
        os.umask(old_umask)
    listener.listen(16)
    logger.info("Хранилище открыто")
    try:
        while True:
            client, _ = listener.accept()
            with client, contextlib.suppress(OSError):
                client.settimeout(_TIMEOUT)
                command = client.makefile("rb").readline(64).strip()
                if command == b"get":
                    client.sendall(answer)
                elif command == b"lock":
                    client.sendall(b"{}\n")
                    return
    finally:
        listener.close()
        home.socket.unlink(missing_ok=True)
        logger.info("Хранилище заперто")


def _ask(home: Home, command: str) -> dict[str, str] | None:
    try:
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(_TIMEOUT)
            client.connect(str(home.socket))
            client.sendall(command.encode() + b"\n")
            line = client.makefile("rb").readline()
        return json.loads(line) if line else None
    except (OSError, ValueError):
        return None
