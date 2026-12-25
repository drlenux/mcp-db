"""Каталог db-mcp: хранилище, сокет с ключом, журнал и список запущенных серверов."""

import contextlib
import json
import logging
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from logging.handlers import WatchedFileHandler
from pathlib import Path

from db_mcp.errors import ConfigError

_LOG_MAX_BYTES = 5_000_000


@dataclass(frozen=True)
class ServerInfo:
    pid: int
    transport: str
    started: float


@dataclass(frozen=True)
class Home:
    root: Path

    @classmethod
    def open(cls, root: Path | None = None) -> "Home":
        chosen = root or Path(os.environ.get("MCP_DB_HOME") or "~/.db-mcp")
        home = cls(chosen.expanduser().resolve())
        try:
            for path in (home.root, home.servers_dir):
                path.mkdir(mode=0o700, parents=True, exist_ok=True)
                # Сокет отдаёт ключ любому, кто до него дотянется, поэтому каталог только наш.
                path.chmod(0o700)
        except OSError as exc:
            raise ConfigError(f"Каталог {home.root} недоступен: {exc.strerror}") from exc
        return home

    @property
    def vault(self) -> Path:
        return self.root / "vault.db"

    @property
    def socket(self) -> Path:
        return self.root / "agent.sock"

    @property
    def log(self) -> Path:
        return self.root / "db-mcp.log"

    @property
    def servers_dir(self) -> Path:
        return self.root / "servers"

    @contextmanager
    def registered(self, transport: str) -> Iterator[None]:
        """Пока сервер работает, TUI видит его в статусе."""
        path = self.servers_dir / f"{os.getpid()}.json"
        path.write_text(json.dumps({"transport": transport, "started": time.time()}))
        try:
            yield
        finally:
            path.unlink(missing_ok=True)

    def servers(self) -> list[ServerInfo]:
        found = []
        for path in self.servers_dir.glob("*.json"):
            try:
                pid = int(path.stem)
                body = json.loads(path.read_text())
                info = ServerInfo(pid, str(body["transport"]), float(body["started"]))
            except (OSError, ValueError, KeyError):
                continue
            if _alive(pid):
                found.append(info)
            else:
                # Сервер убили сигналом, и он не успел убрать за собой.
                path.unlink(missing_ok=True)
        return sorted(found, key=lambda item: item.started)

    def start_logging(self) -> None:
        """Журнал общий для всех процессов: каждый дописывает строки в конец файла."""
        if self.log.is_file() and self.log.stat().st_size > _LOG_MAX_BYTES:
            # Другой процесс мог переименовать файл первым.
            with contextlib.suppress(FileNotFoundError):
                self.log.replace(self.log.with_suffix(".log.1"))
        os.close(os.open(self.log, os.O_CREAT | os.O_WRONLY, 0o600))
        logger = logging.getLogger("db_mcp")
        for old in [item for item in logger.handlers if isinstance(item, WatchedFileHandler)]:
            logger.removeHandler(old)
            old.close()
        handler = WatchedFileHandler(self.log, encoding="utf-8")
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(process)d] %(levelname)s %(message)s")
        )
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True
