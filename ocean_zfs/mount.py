"""Представлять scoped storage API как папку Linux через FUSE.

Клиент работает на worker; контейнер получает bind этого mount.
Файлы целиком буферизуются в памяти и сохраняются через HTTPS.
Это ограниченный POSIX subset, а не полноценная замена NFS.
Опциональная зависимость CLI: python3-fusepy и libfuse2.
"""

import argparse
import base64
import errno
import json
import os
import stat
import time
from pathlib import Path

from .client import Client
from .errors import StorageError
from .files import MAX_FILE


class Workspace:
    """Переводить FUSE callbacks в операции одного storage grant.

    handles связывает локальные FD с путями, entries хранит общий буфер
    каждого открытого файла. Сервер остаётся источником прав и ревизий.
    """

    def __init__(self, client, grant_id):
        """Связать mount с HTTPS-клиентом и выданным grant ID."""
        self.client, self.grant_id = client, grant_id
        self.handles, self.entries = {}, {}
        self.next_handle = 1

    @staticmethod
    def path(value):
        """Убрать FUSE-префикс /; окончательно путь проверяет сервер."""
        return value[1:] if value.startswith("/") else value

    def rpc(self, operation, **data):
        """Выполнить scoped RPC и преобразовать отказ API в errno."""
        try:
            return self.client.call(
                "workspace." + operation, grant_id=self.grant_id, **data
            )
        except StorageError as error:
            code = {
                "NotFound": errno.ENOENT,
                "AlreadyExists": errno.EEXIST,
                "QuotaExceeded": errno.ENOSPC,
                "TooLarge": errno.EFBIG,
                "RevisionConflict": errno.ESTALE,
                "LockConflict": errno.EBUSY,
                "WriterPhase": errno.EROFS,
            }.get(error.code, errno.EACCES)
            raise OSError(code, error.code) from None

    def getattr(self, path, fh=None):
        """Вернуть stat, учитывая ещё не сохранённый локальный буфер."""
        name = self.path(path)
        if name in self.entries:
            entry = self.entries[name]
            return dict(
                st_mode=stat.S_IFREG | entry["mode"],
                st_nlink=1,
                st_size=len(entry["content"]),
                st_uid=os.getuid(),
                st_gid=os.getgid(),
                st_mtime=time.time(),
                st_ctime=time.time(),
                st_atime=time.time(),
            )
        info = self.rpc("stat", path=name)
        return dict(
            st_mode=(
                stat.S_IFDIR if info["type"] == "directory" else stat.S_IFREG
            )
            | info["mode"],
            st_nlink=2 if info["type"] == "directory" else 1,
            st_size=info["size"],
            st_uid=os.getuid(),
            st_gid=os.getgid(),
            st_ino=info["inode"],
            st_mtime=info["mtime_ns"] / 1e9,
            st_ctime=info["mtime_ns"] / 1e9,
            st_atime=info["mtime_ns"] / 1e9,
        )

    def readdir(self, path, fh):
        """Запросить содержимое каталога относительно корня grant."""
        return [".", "..", *self.rpc("list", path=self.path(path))["entries"]]

    def open(self, path, flags):
        """Загрузить файл при первом open и выдать локальный handle.

        Несколько handles одного пути разделяют буфер и счётчик refs.
        O_TRUNC меняет буфер; durable сохранение происходит при flush.
        """
        name = self.path(path)
        if name not in self.entries:
            value = self.rpc("read", path=name)
            info = self.rpc("stat", path=name)
            self.entries[name] = {
                "content": bytearray(base64.b64decode(value["content"])),
                "revision": value["revision"],
                "dirty": False,
                "mode": info["mode"],
                "refs": 0,
            }
        entry = self.entries[name]
        if flags & os.O_TRUNC:
            entry["content"].clear()
            entry["dirty"] = True
        handle = self.next_handle
        self.next_handle += 1
        self.handles[handle] = name
        entry["refs"] += 1
        return handle

    def create(self, path, mode, fi=None):
        """Создать пустой удалённый файл и открыть локальный handle."""
        self.rpc(
            "write",
            path=self.path(path),
            content="",
            expected_revision=None,
            mode=mode & 0o777,
        )
        return self.open(path, os.O_RDWR)

    def read(self, path, size, offset, fh):
        """Вернуть запрошенный диапазон уже загруженного буфера."""
        return bytes(
            self.entries[self.handles[fh]]["content"][offset : offset + size]
        )

    def write(self, path, buf, offset, fh):
        """Изменить буфер, не подтверждая сохранение на Storage Server."""
        entry = self.entries[self.handles[fh]]
        if offset + len(buf) > MAX_FILE:
            raise OSError(errno.EFBIG, "File exceeds MVP limit")
        content = entry["content"]
        if offset + len(buf) > len(content):
            content.extend(b"\0" * (offset + len(buf) - len(content)))
        content[offset : offset + len(buf)] = buf
        entry["dirty"] = True
        return len(buf)

    def flush(self, path, fh):
        """Сохранить грязный буфер с ожидаемой серверной ревизией.

        Буфер помечается чистым только после успешного ответа сервера.
        При ошибке данные остаются dirty; полноценный recovery этого
        буфера после падения клиента в прототипе ещё не реализован.
        """
        name = self.handles[fh]
        entry = self.entries[name]
        # Даже flush без записи проверяет grant на сервере. Ранее
        # загруженные байты при этом остаются в локальном буфере.
        if not entry["dirty"]:
            self.rpc("stat", path=name)
            return 0
        result = self.rpc(
            "write",
            path=name,
            content=base64.b64encode(entry["content"]).decode(),
            expected_revision=entry["revision"],
            mode=entry["mode"],
        )
        entry["revision"], entry["dirty"] = result["revision"], False
        return 0

    def fsync(self, path, datasync, fh):
        """Дождаться подтверждённой записи полного буфера на сервере."""
        return self.flush(path, fh)

    def release(self, path, fh):
        """Сохранить файл и освободить буфер после последнего handle."""
        self.flush(path, fh)
        name = self.handles.pop(fh)
        entry = self.entries[name]
        entry["refs"] -= 1
        if entry["refs"] == 0:
            del self.entries[name]
        return 0

    def truncate(self, path, length, fh=None):
        """Изменить длину буфера, дополняя расширение нулевыми байтами."""
        if not 0 <= length <= MAX_FILE:
            raise OSError(errno.EFBIG, "File exceeds MVP limit")
        owned = fh is None
        if owned:
            fh = self.open(path, os.O_RDWR)
        entry = self.entries[self.handles[fh]]
        content = entry["content"]
        if length < len(content):
            del content[length:]
        else:
            content.extend(b"\0" * (length - len(content)))
        entry["dirty"] = True
        if owned:
            self.release(path, fh)
        return 0

    def mkdir(self, path, mode):
        """Создать каталог через API; права задаёт серверная политика."""
        self.rpc("mkdir", path=self.path(path))
        return 0

    def unlink(self, path):
        """Удалить закрытый файл с проверкой его текущей ревизии."""
        name = self.path(path)
        if name in self.entries:
            raise OSError(errno.EBUSY, "Cannot unlink an open file in MVP")
        current = self.rpc("read", path=name)
        self.rpc("remove", path=name, expected_revision=current["revision"])
        return 0

    def rmdir(self, path):
        """Удалить пустой каталог через scoped API."""
        self.rpc("remove", path=self.path(path))
        return 0

    def rename(self, old, new):
        """Переименовать закрытый объект с CAS для заменяемого файла."""
        old, new = self.path(old), self.path(new)
        if any(
            n == old
            or n.startswith(old + "/")
            or n == new
            or n.startswith(new + "/")
            for n in self.entries
        ):
            raise OSError(errno.EBUSY, "Cannot rename open files in MVP")
        try:
            expected = self.rpc("read", path=new)["revision"]
        except OSError as error:
            if error.errno != errno.ENOENT:
                raise
            expected = None
        self.rpc(
            "rename", path=old, target=new, expected_target_revision=expected
        )
        return 0

    def chmod(self, path, mode):
        """Обновить permission bits каталога либо буферизованного файла."""
        if stat.S_ISDIR(self.getattr(path)["st_mode"]):
            self.rpc("chmod", path=self.path(path), mode=mode & 0o777)
            return 0
        handle = self.open(path, os.O_RDWR)
        entry = self.entries[self.handles[handle]]
        entry["mode"], entry["dirty"] = mode & 0o777, True
        return self.release(path, handle)

    def utimens(self, path, times=None):
        """Передать серверу времена доступа и изменения в наносекундах."""
        values = times or (time.time(), time.time())
        self.rpc(
            "utimens",
            path=self.path(path),
            times_ns=[int(value * 1e9) for value in values],
        )
        return 0


def main():
    """Загрузить приватную конфигурацию и запустить FUSE foreground.

    Grant token и ключ сертификата остаются у worker, вне контейнера.
    Флаг allow-other нужен только для разрешённого доступа к mount
    из других локальных процессов, включая Docker-контейнер.
    """
    try:
        from fusepy import FUSE, FuseOSError, Operations
    except ImportError:
        from fuse import FUSE, FuseOSError, Operations
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("mountpoint")
    parser.add_argument("--allow-other", action="store_true")
    args = parser.parse_args()
    config = json.loads(Path(args.config).read_text())
    grant = config.pop("grant_id")
    client = Workspace(Client(**config), grant)

    class Adapter(Operations):
        """Связать Workspace с callbacks установленной FUSE-библиотеки."""

        pass

    for name in (
        "getattr",
        "readdir",
        "open",
        "create",
        "read",
        "write",
        "flush",
        "fsync",
        "release",
        "truncate",
        "mkdir",
        "unlink",
        "rmdir",
        "rename",
        "chmod",
        "utimens",
    ):

        def wrap(method):
            def wrapped(self, *a, **kw):
                try:
                    return method(*a, **kw)
                except OSError as error:
                    raise FuseOSError(error.errno or errno.EIO) from None
                except Exception:
                    raise FuseOSError(errno.EIO) from None

            return wrapped

        setattr(Adapter, name, wrap(getattr(client, name)))
    FUSE(
        Adapter(),
        args.mountpoint,
        foreground=True,
        nothreads=True,
        allow_other=args.allow_other,
        default_permissions=True,
        attr_timeout=0,
        entry_timeout=0,
        negative_timeout=0,
        direct_io=True,
    )


if __name__ == "__main__":
    main()
