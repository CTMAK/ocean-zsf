"""Ошибки storage API с устойчивыми кодами и HTTP-статусами."""


class StorageError(Exception):
    """Описывать ожидаемый отказ без раскрытия внутренних данных."""

    def __init__(self, code, message, status=400):
        """Сохранить код, публичное сообщение и статус ответа."""
        super().__init__(message)
        self.code = code
        self.status = status


def require(condition, code, message, status=400):
    """Прервать операцию StorageError, если условие не выполнено."""
    if not condition:
        raise StorageError(code, message, status)
