"""TUI: мастер-пароль, список подключений, статус серверов и журнал."""

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, ClassVar

from rich.markup import escape
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    Header,
    Input,
    Label,
    Log,
    Select,
    SelectionList,
    Static,
    TabbedContent,
    TabPane,
)

from db_mcp import agent
from db_mcp.config import ConnectionConfig, parse_connection
from db_mcp.errors import UserFacingError
from db_mcp.home import Home
from db_mcp.manager import ConnectionManager
from db_mcp.vault import Vault

_OPERATIONS = ("select", "insert", "update", "delete", "truncate", "drop", "create", "alter")
_DRIVERS = ("postgresql", "mysql", "mariadb", "sqlite")
_LOG_TAIL_BYTES = 64_000


class PasswordScreen(ModalScreen[None]):
    """Ввод мастер-пароля, а при первом запуске — его создание."""

    BINDINGS: ClassVar[list[BindingType]] = [Binding("escape", "app.quit", "Выход")]

    def __init__(self, home: Home) -> None:
        super().__init__()
        self._home = home
        self._vault = Vault(home.vault)
        self._creating = not self._vault.exists

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            if self._creating:
                yield Label("Новое хранилище", classes="title")
                yield Label("Забытый пароль восстановить нельзя: он нигде не записан.")
            else:
                yield Label("Хранилище заперто", classes="title")
            yield Input(password=True, placeholder="Мастер-пароль", id="password")
            if self._creating:
                yield Input(password=True, placeholder="Ещё раз", id="repeat")
            yield Label("", id="error", classes="error")
            with Horizontal(classes="buttons"):
                yield Button("Создать" if self._creating else "Открыть", variant="primary", id="ok")

    def on_mount(self) -> None:
        self.query_one("#password", Input).focus()

    @on(Input.Submitted, "#password")
    def _next(self) -> None:
        if self._creating:
            self.query_one("#repeat", Input).focus()
        else:
            self._submit()

    @on(Input.Submitted, "#repeat")
    @on(Button.Pressed, "#ok")
    def _submit(self) -> None:
        button = self.query_one("#ok", Button)
        if button.disabled:
            return
        password = self.query_one("#password", Input).value
        if self._creating and self.query_one("#repeat", Input).value != password:
            self._fail("Пароли не совпали.")
            return
        button.disabled = True
        self.query_one("#error", Label).update("Проверяю…")
        self._open(password)

    @work(thread=True)
    def _open(self, password: str) -> None:
        # scrypt намеренно медленный, в потоке он не морозит экран.
        try:
            key = self._vault.create(password) if self._creating else self._vault.unlock(password)
            agent.unlock(self._home, key)
        except UserFacingError as exc:
            self.app.call_from_thread(self._fail, str(exc))
            return
        self.app.call_from_thread(self.dismiss)

    def _fail(self, message: str) -> None:
        self.query_one("#error", Label).update(escape(message))
        self.query_one("#ok", Button).disabled = False
        self.query_one("#password", Input).focus()


class ConfirmScreen(ModalScreen[bool]):
    BINDINGS: ClassVar[list[BindingType]] = [Binding("escape", "dismiss(False)", "Отмена")]

    def __init__(self, question: str) -> None:
        super().__init__()
        self._question = question

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(escape(self._question), classes="title")
            with Horizontal(classes="buttons"):
                yield Button("Отмена", id="no")
                yield Button("Удалить", variant="error", id="yes")

    @on(Button.Pressed)
    def _answer(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "yes")


class ConnectionScreen(ModalScreen[bool]):
    """Форма подключения. Сохранённые пароли не показывает: пустое поле оставляет прежний."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "dismiss(False)", "Отмена"),
        Binding("ctrl+s", "save", "Сохранить"),
    ]

    def __init__(
        self,
        save: Callable[[str, ConnectionConfig, bool], None],
        name: str = "",
        current: ConnectionConfig | None = None,
    ) -> None:
        super().__init__()
        self._save = save
        self._name = name
        self._current = current

    def compose(self) -> ComposeResult:
        conn = self._current
        auth = conn.auth if conn else None
        ssh = conn.ssh if conn else None
        keep = "Пусто — оставить прежний" if conn else ""
        with VerticalScroll(classes="dialog form"):
            yield Label("Изменить подключение" if conn else "Новое подключение", classes="title")
            yield from _field("Имя", "name", self._name, "local-env", disabled=conn is not None)
            yield Label("Драйвер")
            yield Select(
                [(item, item) for item in _DRIVERS],
                value=conn.driver if conn else "postgresql",
                allow_blank=False,
                id="driver",
            )
            yield from _field("Хост (не для sqlite)", "host", conn.host if conn else "")
            yield from _field("Порт", "port", conn.port if conn else "", "5432 или 3306")
            yield from _field("Пользователь", "user", auth.user if auth else "")
            yield from _field("Пароль", "db-password", "", keep, password=True)
            yield from _field(
                "Базы через запятую, для sqlite полный путь к файлу",
                "databases",
                ", ".join(conn.databases) if conn else "",
            )
            yield Label("Разрешённые операции (пробел — отметить)")
            allowed = conn.allow if conn else ["select"]
            yield SelectionList(
                *[(item, item, item in allowed) for item in _OPERATIONS], id="allow"
            )
            yield Label("SSH-туннель, если нужен", classes="title")
            yield from _field("SSH-хост", "ssh-host", ssh.host if ssh else "")
            yield from _field("SSH-порт", "ssh-port", ssh.port if ssh else "", "22")
            yield from _field("SSH-пользователь", "ssh-user", ssh.user if ssh else "")
            yield from _field("SSH-ключ", "ssh-key", ssh.key if ssh else "", "~/.ssh/id_ed25519")
            yield from _field("SSH-пароль", "ssh-password", "", keep, password=True)
            yield Label("", id="error", classes="error")
            with Horizontal(classes="buttons"):
                yield Button("Отмена", id="cancel")
                yield Button("Сохранить", variant="primary", id="save")

    @on(Button.Pressed, "#cancel")
    def _cancel(self) -> None:
        self.dismiss(False)

    @on(Button.Pressed, "#save")
    def action_save(self) -> None:
        name = self._value("name")
        try:
            conn = parse_connection(name, self._body())
            self._save(name, conn, self._current is None)
        except UserFacingError as exc:
            label = self.query_one("#error", Label)
            label.update(escape(str(exc)))
            label.scroll_visible()
            return
        self.dismiss(True)

    def _value(self, field: str) -> str:
        return self.query_one(f"#{field}", Input).value.strip()

    def _body(self) -> dict[str, Any]:
        old = self._current
        driver = self.query_one("#driver", Select).value
        body: dict[str, Any] = {
            "driver": driver,
            "databases": [
                item.strip() for item in self._value("databases").split(",") if item.strip()
            ],
            "allow": [
                item for item in _OPERATIONS if item in self.query_one(SelectionList).selected
            ],
        }
        if old is not None:
            body["statement_timeout_ms"] = old.statement_timeout_ms
        if driver == "sqlite":
            return body
        body["host"] = self._value("host")
        body["port"] = self._value("port") or None
        # Пароли не обрезаем: пробел по краям может быть их частью.
        password = self.query_one("#db-password", Input).value
        if not password and old is not None and old.auth is not None:
            password = old.auth.password
        body["auth"] = {"user": self._value("user"), "password": password}
        if self._value("ssh-host"):
            ssh_password = self.query_one("#ssh-password", Input).value or None
            if ssh_password is None and old is not None and old.ssh is not None:
                ssh_password = old.ssh.password
            body["ssh"] = {
                "host": self._value("ssh-host"),
                "port": self._value("ssh-port") or 22,
                "user": self._value("ssh-user"),
                "key": self._value("ssh-key") or None,
                "password": ssh_password,
            }
        return body


def _field(
    label: str,
    field: str,
    value: object,
    placeholder: str = "",
    *,
    password: bool = False,
    disabled: bool = False,
) -> ComposeResult:
    yield Label(label)
    yield Input(
        value="" if value is None else str(value),
        placeholder=placeholder,
        password=password,
        disabled=disabled,
        id=field,
    )


class LogTail:
    """Новые строки журнала. Переживает его ротацию."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._inode = 0
        self._offset = 0

    def read(self) -> str:
        try:
            with self._path.open("rb") as file:
                file.seek(0, 2)
                size, inode = file.tell(), self._path.stat().st_ino
                if inode != self._inode or size < self._offset:
                    self._inode = inode
                    self._offset = max(0, size - _LOG_TAIL_BYTES)
                file.seek(self._offset)
                data = file.read()
        except OSError:
            return ""
        # Незаконченную строку заберём в следующий раз.
        data = data[: data.rfind(b"\n") + 1]
        self._offset += len(data)
        return data.decode("utf-8", errors="replace")


class DbMcpApp(App[None]):
    TITLE = "db-mcp"
    CSS = """
    PasswordScreen, ConfirmScreen, ConnectionScreen { align: center middle; }
    .dialog {
        width: 72; max-width: 95%; height: auto; max-height: 95%;
        padding: 1 2; border: round $primary; background: $surface;
    }
    .form { height: 95%; }
    .title { text-style: bold; margin-bottom: 1; }
    .error { color: $error; width: 100%; }
    .buttons { height: auto; align-horizontal: right; }
    .buttons Button { margin-left: 2; }
    #allow { height: 10; }
    #summary { padding: 1; height: auto; }
    #servers { height: 1fr; }
    """
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("a", "add", "Добавить"),
        Binding("e", "edit", "Изменить"),
        Binding("d", "delete", "Удалить"),
        Binding("t", "check", "Проверить"),
        Binding("l", "lock", "Запереть"),
        Binding("q", "quit", "Выход"),
    ]

    def __init__(self, home: Home) -> None:
        super().__init__()
        self._home = home
        self._vault = Vault(home.vault)
        self._manager = ConnectionManager(lambda: agent.load_connections(home))
        self._tail = LogTail(home.log)
        self._connections: dict[str, ConnectionConfig] = {}
        # Итог проверки вместе с настройками: после правки он уже не относится к делу.
        self._checks: dict[str, tuple[ConnectionConfig, str]] = {}

    def compose(self) -> ComposeResult:
        yield Header()
        with TabbedContent():
            with TabPane("Подключения", id="tab-connections"):
                yield DataTable(id="connections", cursor_type="row")
            with TabPane("Статус", id="tab-status"):
                yield Static(id="summary")
                yield DataTable(id="servers", cursor_type="none")
            with TabPane("Журнал", id="tab-logs"):
                yield Log(id="log", max_lines=5_000)
        yield Footer()

    def on_mount(self) -> None:
        self._table("connections").add_columns(
            "Имя", "Проверка", "Драйвер", "Адрес", "Базы", "Разрешено"
        )
        self._table("servers").add_columns("PID", "Транспорт", "Запущен")
        self.refresh_all()
        self.set_interval(1.5, self.refresh_all)

    def on_unmount(self) -> None:
        self._manager.close()

    def refresh_all(self) -> None:
        lines = self._tail.read()
        # Во время выхода экрана с вкладками уже может не быть.
        if not self.screen_stack:
            return
        main = self.screen_stack[0]
        if lines:
            main.query_one("#log", Log).write(lines)
        problem = ""
        try:
            self._connections = agent.load_connections(self._home)
        except UserFacingError as exc:
            self._connections = {}
            self._checks.clear()
            if agent.get_key(self._home) is None or not self._vault.exists:
                self._ask_password()
            else:
                problem = str(exc)
        self._show_connections()
        self._show_status(problem)

    def _ask_password(self) -> None:
        if any(isinstance(screen, PasswordScreen) for screen in self.screen_stack):
            return
        # Форма под замком уже не сохранится, закрываем её.
        while len(self.screen_stack) > 1:
            self.pop_screen()
        self.push_screen(PasswordScreen(self._home), lambda _: self.refresh_all())

    def _show_connections(self) -> None:
        rows = []
        for name, conn in self._connections.items():
            address = f"{conn.host}:{conn.port}" if conn.host else "файл"
            if conn.ssh is not None:
                address += f" через {conn.ssh.host}"
            checked = self._checks.get(name)
            rows.append(
                (
                    name,
                    checked[1] if checked and checked[0] == conn else "—",
                    conn.driver,
                    address,
                    ", ".join(conn.databases),
                    ", ".join(conn.allow),
                )
            )
        _fill(self._table("connections"), rows)

    def _show_status(self, problem: str) -> None:
        servers = self._home.servers()
        _fill(
            self._table("servers"),
            [
                (
                    str(item.pid),
                    item.transport,
                    time.strftime("%d.%m %H:%M:%S", time.localtime(item.started)),
                )
                for item in servers
            ],
        )
        state = "открыто" if self._connections or agent.get_key(self._home) else "заперто"
        text = (
            f"Хранилище: {state} ({self._home.vault})\n"
            f"Подключений: {len(self._connections)}\n"
            f"Запущено MCP-серверов: {len(servers)}"
        )
        if problem:
            text += f"\nОшибка: {problem}"
        self.screen_stack[0].query_one("#summary", Static).update(escape(text))

    def _table(self, name: str) -> DataTable[str]:
        return self.screen_stack[0].query_one(f"#{name}", DataTable)

    def _selected(self) -> str | None:
        table = self._table("connections")
        if not self._connections or not table.is_valid_row_index(table.cursor_row):
            self.notify("Сначала добавьте подключение: клавиша a.", severity="warning")
            return None
        return list(self._connections)[table.cursor_row]

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        # Пока открыто окно, клавиши основного экрана не действуют.
        if action in {"add", "edit", "delete", "check", "lock"}:
            return len(self.screen_stack) == 1
        return True

    def _key(self) -> bytes:
        key = agent.get_key(self._home)
        if key is None:
            raise UserFacingError("Хранилище заперто.")
        return key

    def _store(self, name: str, conn: ConnectionConfig, is_new: bool) -> None:
        key = self._key()
        if is_new and name in self._vault.load(key):
            raise UserFacingError(f"Подключение {name} уже есть.")
        self._vault.put(key, name, conn)

    def action_add(self) -> None:
        self.push_screen(ConnectionScreen(self._store), lambda _: self.refresh_all())

    def action_edit(self) -> None:
        name = self._selected()
        if name is not None:
            form = ConnectionScreen(self._store, name, self._connections[name])
            self.push_screen(form, lambda _: self.refresh_all())

    def action_delete(self) -> None:
        name = self._selected()
        if name is None:
            return

        def done(confirmed: bool | None) -> None:
            if not confirmed:
                return
            try:
                self._vault.delete(self._key(), name)
            except UserFacingError as exc:
                self.notify(escape(str(exc)), severity="error")
            self.refresh_all()

        self.push_screen(ConfirmScreen(f"Удалить подключение {name}?"), done)

    def action_lock(self) -> None:
        agent.lock(self._home)
        self.refresh_all()

    def action_check(self) -> None:
        name = self._selected()
        if name is not None:
            conn = self._connections[name]
            self._checks[name] = (conn, "проверяю…")
            self._show_connections()
            self._check(name, conn)

    @work(thread=True)
    def _check(self, name: str, conn: ConnectionConfig) -> None:
        result, problem = "", ""
        try:
            slowest = max(self._manager.ping(name, database) for database in conn.databases)
            result = f"работает, {slowest} мс"
        except UserFacingError as exc:
            result, problem = "ошибка", str(exc)
        self.call_from_thread(self._checked, name, conn, result, problem)

    def _checked(self, name: str, conn: ConnectionConfig, result: str, problem: str) -> None:
        self._checks[name] = (conn, result)
        if problem:
            self.notify(escape(problem), title=name, severity="error", timeout=15)
        self._show_connections()


def _fill(table: DataTable[str], rows: list[tuple[str, ...]]) -> None:
    """Обновить строки, не сбивая курсор, если ничего не изменилось."""
    current = [tuple(table.get_row_at(index)) for index in range(table.row_count)]
    if current == rows:
        return
    cursor = table.cursor_row
    table.clear()
    for row in rows:
        table.add_row(*row)
    table.move_cursor(row=min(cursor, max(len(rows) - 1, 0)))
