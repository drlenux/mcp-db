import shutil
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from db_mcp import agent
from db_mcp.home import Home


@pytest.fixture
def home() -> Iterator[Home]:
    # Не tmp_path: путь к unix-сокету на macOS не длиннее 104 символов.
    root = Path(tempfile.mkdtemp(prefix="dbmcp", dir="/tmp"))
    opened = Home.open(root)
    yield opened
    agent.lock(opened)
    shutil.rmtree(root)
