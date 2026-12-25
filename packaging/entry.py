"""Точка входа для бинарника PyInstaller."""

import os
import sys

# Фоновый процесс с ключом живёт дольше TUI. Без этого он работал бы из временного каталога
# родителя, который PyInstaller удаляет при выходе.
os.environ["PYINSTALLER_RESET_ENVIRONMENT"] = "1"

# agent.unlock запускает `python -m db_mcp agent`, а здесь вместо python сам бинарник.
if sys.argv[1:3] == ["-m", "db_mcp"]:
    del sys.argv[1:3]

from db_mcp.__main__ import main  # noqa: E402

main()
