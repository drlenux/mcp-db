ROOT := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))
BIN := $(ROOT)/.venv/bin/db-mcp
PY := $(ROOT)/.venv/bin/python
PORT ?= 8000
CLIENT ?=

.DEFAULT_GOAL := help
.PHONY: help sync tui lock import run http setup cursor codex claude test binary

help:
	@printf '%s\n' \
		'make tui                  подключения, статус, журнал; здесь вводится пароль' \
		'make lock                 запереть хранилище' \
		'make import FILE=...      перенести settings.yaml в хранилище' \
		'make run                  запустить MCP по stdio' \
		'make http                 MCP по HTTP на 127.0.0.1:$(PORT)' \
		'make setup                спросить: cursor, codex или claude' \
		'make setup CLIENT=cursor  то же без вопроса (cursor, codex, claude, all)' \
		'make cursor               прописать сервер в Cursor' \
		'make codex                прописать сервер в Codex' \
		'make claude               прописать сервер в Claude Code' \
		'make sync                 поставить зависимости' \
		'make test                 pytest' \
		'make binary               собрать dist/db-mcp для этой системы'

sync:
	uv sync --extra dev

tui: sync
	@exec "$(BIN)" tui

lock:
	@"$(BIN)" lock

import: sync
	@test -n "$(FILE)" || { echo "пример: make import FILE=settings.yaml"; exit 1; }
	@"$(BIN)" import "$(FILE)"

run: sync
	exec "$(BIN)"

http: sync
	exec "$(BIN)" --transport streamable-http --host 127.0.0.1 --port "$(PORT)"

setup: sync
	"$(PY)" "$(ROOT)/scripts/setup_client.py" \
		--root "$(ROOT)" \
		--command "$(BIN)" \
		$(if $(CLIENT),--client $(CLIENT),)

cursor codex claude:
	$(MAKE) setup CLIENT=$@

test: sync
	uv run pytest -q

binary: sync
	uv run --with pyinstaller==6.22.3 pyinstaller --onefile --name db-mcp --noconfirm --clean \
		--distpath "$(ROOT)/dist" --workpath "$(ROOT)/build" --specpath "$(ROOT)/build" \
		--paths "$(ROOT)" --collect-submodules textual --collect-data textual --collect-submodules sqlglot \
		--collect-all psycopg_binary --hidden-import pymysql --copy-metadata mcp \
		"$(ROOT)/packaging/entry.py"
