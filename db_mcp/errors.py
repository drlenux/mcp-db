"""Ошибки, которые можно показать модели без внутренних деталей."""


class UserFacingError(Exception):
    """Сообщение уже безопасно для клиента."""


class ConfigError(UserFacingError):
    """settings.yaml не прочитан или не проходит проверку."""


class DbError(UserFacingError):
    """Подключение или SQL не выполнились."""


class SqlNotAllowed(UserFacingError):
    """Оператор не входит в allow или запрещён правилами сервера."""


class VaultError(UserFacingError):
    """Хранилище подключений не открылось или повреждено."""


class WrongPassword(VaultError):
    """Мастер-пароль не подошёл."""


class VaultLocked(VaultError):
    """Ключа в памяти нет: пользователь ещё не ввёл мастер-пароль."""
