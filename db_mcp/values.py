"""Приведение значений из драйвера к скалярам, которые умеет MCP."""

import json
import math
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

from db_mcp.limits import CELL_MAX_CHARS

Scalar = str | int | float | bool | None
_CUT = "…[truncated]"


def serialize(value: Any) -> Scalar:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        return value
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        # Один байт — два символа hex.
        shown = raw[: CELL_MAX_CHARS // 2].hex()
        return shown if len(raw) <= CELL_MAX_CHARS // 2 else shown + _CUT
    if isinstance(value, (dict, list)):
        return _cut(json.dumps(value, ensure_ascii=False, default=str))
    return _cut(str(value))


def _cut(text: str) -> str:
    return text if len(text) <= CELL_MAX_CHARS else text[:CELL_MAX_CHARS] + _CUT
