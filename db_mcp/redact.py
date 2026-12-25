"""Вырезает пароли из текстов ошибок драйвера и SSH."""

from urllib.parse import quote_plus

from db_mcp.config import ConnectionConfig


def secret_values(conn: ConnectionConfig) -> list[str]:
    found: list[str] = []
    if conn.auth is not None and conn.auth.password:
        found.append(conn.auth.password)
        found.append(quote_plus(conn.auth.password))
    if conn.ssh is not None and conn.ssh.password:
        found.append(conn.ssh.password)
        found.append(quote_plus(conn.ssh.password))
    return found


def redact(text: str, conn: ConnectionConfig) -> str:
    redacted = text
    for secret in sorted(set(secret_values(conn)), key=len, reverse=True):
        redacted = redacted.replace(secret, "***")
    return redacted
