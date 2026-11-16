"""Выполнять файловые операции относительно закреплённых каталогов.

Linux directory FDs и O_NOFOLLOW исключают следование по симлинкам.
Переход на другой filesystem device и hardlinks также запрещены.
Дерево должно изменяться только через storage API: внешние mounts
и прямые писатели не входят в поддерживаемую модель.
"""

import errno
import hashlib
import os
import secrets
import stat
from contextlib import contextmanager

from .errors import StorageError, require

MAX_FILE = 16 * 1024 * 1024


def parts(path, allow_root=False):
    """Проверить относительный путь и вернуть его компоненты.

    Пустая строка обозначает корень только при allow_root=True.
    Запрещены traversal, абсолютные пути и служебные имена Ocean/ZFS.
    Нормализация не должна скрывать запрещённые компоненты.
    """
    require(
        isinstance(path, str) and len(path) <= 4096,
        "InvalidPath",
        "Invalid path",
    )
    if path == "" and allow_root:
        return []
    require(
        path and not path.startswith("/") and "\x00" not in path,
        "InvalidPath",
        "A relative path is required",
    )
    result = path.split("/")
    require(
        all(
            p not in ("", ".", "..", ".zfs")
            and not p.startswith(".ocean-tmp-")
            for p in result
        ),
        "InvalidPath",
        "Reserved or escaping path",
    )
    return result


class Tree:
    """Владеть directory FD корня и ограничивать операции этим деревом.

    close() или выход из with освобождает FD. subtree() создаёт
    отдельный
    владеющий объект; закрытие родителя не закрывает дочернее дерево.
    """

    def __init__(self, root):
        """Открыть корень без следования по симлинку и запомнить device."""
        self.fd = os.open(
            root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        )
        self.device = os.fstat(self.fd).st_dev

    def close(self):
        """Освободить корневой FD; повторное закрытие безопасно."""
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def __enter__(self):
        """Вернуть открытое дерево для использования в with."""
        return self

    def __exit__(self, *args):
        """Закрыть дерево и не подавлять исключение вызывающей стороны."""
        self.close()

    def _directory(self, components):
        """Открыть каталог по компонентам и передать вызывающему его FD.

        Каждый переход выполняется относительно уже открытого каталога.
        Вызывающая сторона обязана закрыть возвращённый дескриптор.
        """
        fd = os.dup(self.fd)
        try:
            for component in components:
                nxt = os.open(
                    component,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                    dir_fd=fd,
                )
                os.close(fd)
                fd = nxt
                require(
                    os.fstat(fd).st_dev == self.device,
                    "BoundaryViolation",
                    "Nested filesystems are not allowed",
                    403,
                )
            return fd
        except BaseException:
            os.close(fd)
            raise

    def subtree(self, path):
        """Закрепить разрешённый подкаталог как корень нового Tree."""
        obj = object.__new__(Tree)
        obj.fd = self._directory(parts(path, allow_root=True))
        obj.device = self.device
        return obj

    @contextmanager
    def parent(self, path):
        """Временно выдать FD родителя и имя последнего компонента."""
        components = parts(path)
        fd = self._directory(components[:-1])
        try:
            yield fd, components[-1]
        finally:
            os.close(fd)

    def stat(self, path):
        """Вернуть метаданные обычного файла или каталога без symlinks."""
        if path == "":
            info = os.fstat(self.fd)
        else:
            with self.parent(path) as (fd, name):
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        require(
            info.st_dev == self.device and not stat.S_ISLNK(info.st_mode),
            "BoundaryViolation",
            "Symlinks and nested filesystems are not allowed",
            403,
        )
        require(
            stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode),
            "UnsupportedType",
            "Only regular files and directories are allowed",
            403,
        )
        if stat.S_ISREG(info.st_mode):
            require(
                info.st_nlink == 1,
                "BoundaryViolation",
                "Hardlinked files are not allowed",
                403,
            )
        return {
            "type": "directory" if stat.S_ISDIR(info.st_mode) else "file",
            "size": info.st_size,
            "mode": stat.S_IMODE(info.st_mode) & 0o777,
            "mtime_ns": info.st_mtime_ns,
            "inode": info.st_ino,
        }

    def list(self, path=""):
        """Перечислить имена, скрыв snapshots и временные файлы Ocean."""
        fd = self._directory(parts(path, allow_root=True))
        try:
            return sorted(
                n
                for n in os.listdir(fd)
                if n != ".zfs" and not n.startswith(".ocean-tmp-")
            )
        finally:
            os.close(fd)

    def read(self, path):
        """Прочитать ограниченный по размеру файл и вернуть bytes и SHA-256.

        NONBLOCK не позволяет зависнуть при открытии FIFO до проверки
        типа.
        Проверяется открытый объект, а не только предшествующий stat
        пути.
        """
        with self.parent(path) as (parent, name):
            fd = os.open(
                name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=parent,
            )
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(fd)
                require(
                    stat.S_ISREG(info.st_mode)
                    and info.st_dev == self.device
                    and info.st_nlink == 1,
                    "BoundaryViolation",
                    "Unsafe file type",
                    403,
                )
                data = stream.read(MAX_FILE + 1)
                require(
                    len(data) <= MAX_FILE,
                    "TooLarge",
                    "File exceeds MVP limit",
                    413,
                )
                return data, hashlib.sha256(data).hexdigest()

    def write(self, path, data, expected, mode=None):
        """Атомарно заменить файл после проверки ожидаемой ревизии.

        Args:
            path: Относительный путь внутри дерева.
            data: Полное новое содержимое файла в bytes.
            expected: SHA-256 текущего содержимого или None для нового
            файла.
            mode: Unix permission bits; None сохраняет текущие права.

        Returns:
            SHA-256 нового содержимого после записи и fsync.

        Вызывающая сторона сериализует проверку ревизии и mutation.
        Ошибка до replace сохраняет старый файл. Ошибка после replace
        требует проверки фактической ревизии: ACK мог не дойти до
        клиента.
        """
        require(
            isinstance(data, bytes) and len(data) <= MAX_FILE,
            "TooLarge",
            "File exceeds MVP limit",
            413,
        )
        # Проверка ревизии и запись требуют общей блокировки Service.
        try:
            _, revision = self.read(path)
            current_mode = self.stat(path)["mode"]
        except FileNotFoundError:
            revision, current_mode = None, 0o600
        require(
            expected == revision,
            "RevisionConflict",
            "File revision changed",
            409,
        )
        with self.parent(path) as (fd, name):
            temporary = ".ocean-tmp-" + secrets.token_hex(16)
            out = os.open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=fd,
            )
            try:
                with os.fdopen(out, "wb") as stream:
                    stream.write(data)
                    os.fchmod(
                        stream.fileno(),
                        (current_mode if mode is None else mode) & 0o777,
                    )
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, name, src_dir_fd=fd, dst_dir_fd=fd)
                os.fsync(fd)
            finally:
                try:
                    os.unlink(temporary, dir_fd=fd)
                except FileNotFoundError:
                    pass
        return hashlib.sha256(data).hexdigest()

    def mkdir(self, path):
        """Создать приватный каталог и синхронизировать запись родителя."""
        with self.parent(path) as (fd, name):
            os.mkdir(name, 0o700, dir_fd=fd)
            os.fsync(fd)

    def remove(self, path, expected=None):
        """Удалить файл с проверкой ревизии либо пустой каталог."""
        info = self.stat(path)
        if info["type"] == "file":
            require(
                expected == self.read(path)[1],
                "RevisionConflict",
                "File revision changed",
                409,
            )
        with self.parent(path) as (fd, name):
            if info["type"] == "directory":
                try:
                    os.rmdir(name, dir_fd=fd)
                except OSError as error:
                    # This rejection precedes mutation. Errors from fsync below
                    # remain uncertain: rmdir may already have succeeded.
                    if error.errno in (errno.ENOTEMPTY, errno.EEXIST):
                        raise StorageError(
                            "DirectoryNotEmpty", "Directory is not empty", 409
                        ) from None
                    raise
            else:
                os.unlink(name, dir_fd=fd)
            os.fsync(fd)

    def chmod(self, path, mode):
        """Изменить обычные permission bits через открытый FD."""
        if path == "":
            os.fchmod(self.fd, mode & 0o777)
            os.fsync(self.fd)
            return
        self.stat(path)
        with self.parent(path) as (parent, name):
            fd = os.open(
                name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=parent,
            )
            try:
                os.fchmod(fd, mode & 0o777)
                os.fsync(fd)
            finally:
                os.close(fd)

    def utimens(self, path, times_ns):
        """Установить пару времён в наносекундах через открытый FD."""
        self.stat(path)
        if path == "":
            os.utime(self.fd, ns=times_ns)
            return
        with self.parent(path) as (parent, name):
            fd = os.open(
                name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=parent,
            )
            try:
                os.utime(fd, ns=times_ns)
                os.fsync(fd)
            finally:
                os.close(fd)

    def rename(self, source, target, expected_target=None):
        """Переименовать объект, проверив ревизию заменяемого файла.

        Замена существующего каталога не поддерживается. Обе directory
        entries синхронизируются до успешного завершения операции.
        """
        self.stat(source)
        with self.parent(source) as (a, name), self.parent(target) as (b, new):
            try:
                destination = self.stat(target)
            except FileNotFoundError:
                require(
                    expected_target is None,
                    "RevisionConflict",
                    "Destination was removed",
                    409,
                )
            else:
                require(
                    destination["type"] == "file",
                    "AlreadyExists",
                    "Destination directory exists",
                    409,
                )
                require(
                    expected_target == self.read(target)[1],
                    "RevisionConflict",
                    "Destination revision changed",
                    409,
                )
            os.rename(name, new, src_dir_fd=a, dst_dir_fd=b)
            os.fsync(a)
            os.fsync(b)
