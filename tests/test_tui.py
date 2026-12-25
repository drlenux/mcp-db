from pathlib import Path

from textual.pilot import Pilot
from textual.widgets import DataTable, Input, Log, Select

from db_mcp import agent
from db_mcp.config import parse_connection
from db_mcp.home import Home
from db_mcp.tui import ConfirmScreen, ConnectionScreen, DbMcpApp, LogTail, PasswordScreen
from db_mcp.vault import Vault

PASSWORD = "correct horse"


async def _until(pilot: Pilot[None], ready) -> None:
    for _ in range(200):
        await pilot.pause(0.05)
        if ready():
            return
    raise AssertionError("экран не дождался нужного состояния")


async def test_create_add_delete_lock(home: Home, tmp_path: Path) -> None:
    home.start_logging()
    app = DbMcpApp(home)
    vault = Vault(home.vault)
    async with app.run_test(size=(120, 60)) as pilot:
        await _until(pilot, lambda: isinstance(app.screen, PasswordScreen))
        app.screen.query_one("#password", Input).value = PASSWORD
        app.screen.query_one("#repeat", Input).value = "другой"
        await pilot.click("#ok")
        assert not vault.exists
        # Кнопка Textual не принимает второй клик, пока играет анимация нажатия.
        await pilot.pause(0.3)
        app.screen.query_one("#repeat", Input).value = PASSWORD
        await pilot.click("#ok")
        await _until(pilot, lambda: len(app.screen_stack) == 1)
        key = agent.get_key(home)
        assert key is not None

        await pilot.press("a")
        await _until(pilot, lambda: isinstance(app.screen, ConnectionScreen))
        app.screen.query_one("#name", Input).value = "local"
        app.screen.query_one("#driver", Select).value = "sqlite"
        app.screen.query_one("#databases", Input).value = "a.db"
        await pilot.press("ctrl+s")
        # Неполный путь: форма остаётся открытой, в хранилище ничего нет.
        assert isinstance(app.screen, ConnectionScreen)
        assert vault.load(key) == {}
        (tmp_path / "a.db").touch()
        app.screen.query_one("#databases", Input).value = str(tmp_path / "a.db")
        await pilot.press("ctrl+s")
        await _until(pilot, lambda: len(app.screen_stack) == 1)
        assert set(vault.load(key)) == {"local"}

        table = app.query_one("#connections", DataTable)
        assert table.row_count == 1
        await pilot.press("t")
        await _until(pilot, lambda: "работает" in table.get_row_at(0)[1])

        await pilot.press("d")
        await _until(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("escape")
        assert set(vault.load(key)) == {"local"}
        await pilot.press("d")
        await _until(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.click("#yes")
        await _until(pilot, lambda: vault.load(key) == {})

        assert "Хранилище открыто" in "\n".join(app.query_one("#log", Log).lines)
        await pilot.press("l")
        await _until(pilot, lambda: isinstance(app.screen, PasswordScreen))
        assert agent.get_key(home) is None

        app.screen.query_one("#password", Input).value = "не тот пароль"
        await pilot.click("#ok")
        await _until(pilot, lambda: not app.screen.query_one("#ok").disabled)
        assert agent.get_key(home) is None


async def test_edit_keeps_password_without_showing_it(home: Home) -> None:
    vault = Vault(home.vault)
    key = vault.create(PASSWORD)
    body = {
        "driver": "pgsql",
        "host": "db",
        "port": 6432,
        "database": ["app"],
        "statement_timeout_ms": 5000,
        "auth": {"user": "app", "password": " db-secret "},
        "ssh": {"host": "bastion", "user": "alex", "password": "ssh-secret"},
    }
    before = parse_connection("prod", body)
    vault.put(key, "prod", before)
    agent.unlock(home, key)
    app = DbMcpApp(home)
    async with app.run_test(size=(120, 60)) as pilot:
        await _until(pilot, lambda: app.query_one("#connections", DataTable).row_count == 1)
        await pilot.press("e")
        await _until(pilot, lambda: isinstance(app.screen, ConnectionScreen))
        assert not any("secret" in item.value for item in app.screen.query(Input))
        app.screen.query_one("#host", Input).value = "db2"
        await pilot.press("ctrl+s")
        await _until(pilot, lambda: len(app.screen_stack) == 1)
    assert vault.load(key)["prod"] == before.model_copy(update={"host": "db2"})


def test_log_tail(tmp_path: Path) -> None:
    path = tmp_path / "x.log"
    tail = LogTail(path)
    assert tail.read() == ""
    path.write_text("раз\nполстр")
    assert tail.read() == "раз\n"
    with path.open("a") as file:
        file.write("оки\n")
    assert tail.read() == "полстроки\n"
    path.rename(tmp_path / "x.log.1")
    path.write_text("новый файл\n")
    assert tail.read() == "новый файл\n"
