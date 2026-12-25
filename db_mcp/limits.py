"""Пределы ответов, чтобы результат запроса не забивал контекст модели."""

DEFAULT_ROW_LIMIT = 50
MAX_ROW_LIMIT = 500
MAX_OFFSET = 100_000
CELL_MAX_CHARS = 2_000
SQL_MAX_CHARS = 100_000
DEFAULT_STATEMENT_TIMEOUT_MS = 30_000
