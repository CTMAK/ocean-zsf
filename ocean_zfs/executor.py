"""Выполнять ограниченные root ZFS operations через Unix socket.

Не принимать shell-код, произвольные dataset names или mountpoints.
Peer UID проверяется локально, namespace и пути задаются root config.
"""

import argparse
import grp
import json
import os
import pwd
import re
import socket
import socketserver
import stat
import struct
import subprocess
from pathlib import Path

from .diagnostics import configure, emit
from .errors import StorageError, require

IDENTIFIER = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
SNAPSHOT = re.compile(r"^ocean-[a-f0-9]{32}$")


def identifier(value):
    """Проверить стабильный ID до включения в имя dataset или key file."""
    require(
        isinstance(value, str) and IDENTIFIER.fullmatch(value),
        "InvalidID",
        "ID must contain lowercase letters, digits or hyphens",
    )
    return value


class ZFS:
    """Ограничивать административные действия subtree одного Ocean pool."""

    def __init__(self, config, runner=subprocess.run):
        """Проверить root config и определить UID/GID файлового API."""
        self.config, self.runner = config, runner
        self.root = config["dataset_root"]
        require(
            re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*/ocean", self.root),
            "InvalidConfig",
            "dataset_root must be POOL/ocean",
        )
        self.uid = pwd.getpwnam(config.get("service_user", "ocean-zfs")).pw_uid
        self.gid = grp.getgrnam(
            config.get("service_group", "ocean-zfs")
        ).gr_gid
        self.mount_root = Path(config.get("mount_root", "/srv/ocean"))
        require(
            str(self.mount_root) == "/srv/ocean",
            "InvalidConfig",
            "Fixed mount root required",
        )

    def run(self, *args):
        """Вызвать zfs без shell и вернуть stdout либо безопасную ошибку."""
        result = self.runner(
            ["/usr/sbin/zfs", *args],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if result.returncode:
            # Клиенту не раскрываются пути и внутренний stderr zfs.
            raise StorageError(
                "ZFSFailure",
                "ZFS operation failed; inspect executor logs",
                503,
            )
        return result.stdout.strip()

    def exists(self, name):
        """Проверить наличие dataset или snapshot по точному имени."""
        result = self.runner(
            ["/usr/sbin/zfs", "list", "-H", "-o", "name", name],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        return result.returncode == 0

    def ensure_parent(self, name):
        """Создать немонтируемый организационный dataset при отсутствии."""
        if not self.exists(name):
            self.run(
                "create",
                "-o",
                "canmount=off",
                "-o",
                "mountpoint=none",
                "-o",
                "sharenfs=off",
                "-o",
                "sharesmb=off",
                name,
            )

    def names(self, owner, project):
        """Построить точные имена project/state datasets из проверенных ID."""
        owner, project = identifier(owner), identifier(project)
        base = f"{self.root}/users/{owner}"
        return {
            "project": f"{base}/projects/{project}",
            "state": f"{base}/session-state/{project}",
        }

    def owned(self, name, project):
        """Проверить наличие dataset и его административную project marker."""
        require(self.exists(name), "NotFound", "Dataset does not exist", 404)
        require(
            self.run("get", "-H", "-o", "value", "ocean:project-id", name)
            == project,
            "OwnershipMismatch",
            "Dataset is not owned by this project",
            409,
        )

    def create(self, request):
        """Создать либо согласованно повторить создание project/state datasets.

        Pool должен быть подготовлен отдельно. Каждому листу назначаются
        свой encryption root, квоты и mountpoint. Root-only key files
        сохраняются для повторного provisioning и загрузки после reboot.
        """
        owner, project = (
            identifier(request["owner_id"]),
            identifier(request["project_id"]),
        )
        quotas = request["quotas"]
        for key in ("live", "total", "state"):
            require(
                type(quotas.get(key)) is int
                and 1024 * 1024 <= quotas[key] <= 2**50,
                "InvalidQuota",
                "Quotas must be explicit byte counts",
            )
        require(
            quotas["total"] >= quotas["live"],
            "InvalidQuota",
            "total must be >= live",
        )
        # Pool создаётся отдельно на подтверждённом пустом диске.
        require(
            self.exists(self.root),
            "NotReady",
            "Ocean root dataset is not bootstrapped",
            503,
        )
        for suffix in (
            "users",
            f"users/{owner}",
            f"users/{owner}/projects",
            f"users/{owner}/session-state",
        ):
            self.ensure_parent(f"{self.root}/{suffix}")
        names = self.names(owner, project)
        result = {}
        for role, name in names.items():
            mount = (
                self.mount_root
                / ("projects" if role == "project" else "session-state")
                / project
            )
            if self.exists(name):
                self.owned(name, project)
                require(
                    self.run("get", "-H", "-o", "value", "mountpoint", name)
                    == str(mount),
                    "MountMismatch",
                    "Unexpected dataset mountpoint",
                    409,
                )
            else:
                require(
                    not mount.exists(),
                    "MountConflict",
                    "Mountpoint already exists",
                    409,
                )
                keydir = Path(
                    self.config.get("key_dir", "/etc/ocean-zfs/keys")
                )
                keydir.mkdir(mode=0o700, parents=True, exist_ok=True)
                keypath = keydir / f"{project}-{role}.key"
                # Повтор create не перезаписывает сохранённый key.
                if not keypath.exists():
                    fd = os.open(
                        keypath, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
                    )
                    with os.fdopen(fd, "wb") as stream:
                        stream.write(os.urandom(32))
                        stream.flush()
                        os.fsync(stream.fileno())
                    directory = os.open(keydir, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        os.fsync(directory)
                    finally:
                        os.close(directory)
                self.run(
                    "create",
                    "-o",
                    f"mountpoint={mount}",
                    "-o",
                    "canmount=on",
                    "-o",
                    f"ocean:project-id={project}",
                    "-o",
                    f"ocean:owner-id={owner}",
                    "-o",
                    f"ocean:role={role}",
                    "-o",
                    "compression=lz4",
                    "-o",
                    "atime=off",
                    "-o",
                    "recordsize=128K",
                    "-o",
                    "sync=standard",
                    "-o",
                    "acltype=posixacl",
                    "-o",
                    "xattr=sa",
                    "-o",
                    "dedup=off",
                    "-o",
                    "sharenfs=off",
                    "-o",
                    "sharesmb=off",
                    "-o",
                    "devices=off",
                    "-o",
                    "setuid=off",
                    "-o",
                    "encryption=aes-256-gcm",
                    "-o",
                    "keyformat=raw",
                    "-o",
                    f"keylocation=file://{keypath}",
                    "-o",
                    f"refquota={
                        quotas['live']
                        if role == 'project'
                        else quotas['state']
                    }",
                    "-o",
                    f"quota={
                        quotas['total']
                        if role == 'project'
                        else quotas['state']
                    }",
                    name,
                )
            # Не меняем права пустого mountpoint вместо dataset.
            require(
                self.run("get", "-H", "-o", "value", "mounted", name) == "yes",
                "NotMounted",
                "Dataset is not mounted",
                503,
            )
            os.chown(mount, self.uid, self.gid)
            os.chmod(mount, 0o700)
            result[role] = {
                "dataset": name,
                "path": str(mount),
                "guid": self.run("get", "-H", "-o", "value", "guid", name),
            }
        return result

    def execute(self, request):
        """Исполнить allowlisted операцию в управляемом namespace.

        Purge удаляет live datasets после точного confirmation, но не
        внешние backup или keys. Clones/holds блокируют destroy; force
        и recursive clone destruction не используются.
        """
        operation = request.get("operation")
        if operation == "health":
            return {
                "dataset_root": self.root,
                "available": self.exists(self.root),
            }
        if operation == "create":
            return self.create(request)
        if operation == "purge":
            project = identifier(request["project_id"])
            require(
                request.get("confirmation") == project,
                "ConfirmationRequired",
                "Exact project ID confirmation required",
            )
            names = self.names(request["owner_id"], project)
            for name in names.values():
                if self.exists(name):
                    self.owned(name, project)
                    # Clones/holds блокируют destroy; force и -R запрещены.
                    self.run("destroy", "-r", name)
            return {
                "live_datasets_removed": True,
                "external_backup_removed": False,
            }
        require(
            operation in ("snapshot", "snapshot-delete", "clone"),
            "InvalidOperation",
            "Unsupported control operation",
        )
        project = identifier(request["project_id"])
        names = self.names(request["owner_id"], project)
        snapshot = request.get("snapshot")
        require(
            isinstance(snapshot, str) and SNAPSHOT.fullmatch(snapshot),
            "InvalidSnapshot",
            "Invalid managed snapshot name",
        )
        for name in names.values():
            self.owned(name, project)
        if operation == "snapshot-delete":
            for name in names.values():
                reference = f"{name}@{snapshot}"
                if self.exists(reference):
                    self.run("destroy", reference)
            return {"deleted": True}
        if operation == "snapshot":
            refs = [f"{name}@{snapshot}" for name in names.values()]
            present = [self.exists(ref) for ref in refs]
            require(
                all(present) or not any(present),
                "PartialFailure",
                "Incomplete snapshot pair",
                409,
            )
            if not any(present):
                self.run("snapshot", *refs)
            return {role: f"{name}@{snapshot}" for role, name in names.items()}
        recovery = identifier(request["recovery_id"])
        destination = f"{self.root}/service/recovery/{recovery}"
        mount = self.mount_root / "recovery" / recovery
        self.ensure_parent(f"{self.root}/service")
        self.ensure_parent(f"{self.root}/service/recovery")
        require(
            self.exists(f"{names['project']}@{snapshot}"),
            "NotFound",
            "Snapshot not found",
            404,
        )
        require(
            not self.exists(destination) and not mount.exists(),
            "AlreadyExists",
            "Recovery destination exists",
            409,
        )
        self.run(
            "clone",
            "-o",
            f"mountpoint={mount}",
            "-o",
            "canmount=on",
            "-o",
            "readonly=on",
            "-o",
            "sharenfs=off",
            "-o",
            "sharesmb=off",
            f"{names['project']}@{snapshot}",
            destination,
        )
        return {"dataset": destination, "path": str(mount)}


class ControlClient:
    """Соединять непривилегированный API с локальным ZFS executor."""

    def __init__(self, path):
        """Сохранить Unix socket path из приватной конфигурации."""
        self.path = path

    def execute(self, request):
        """Отправить один JSON request и разобрать result или error."""
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(150)
            conn.connect(self.path)
            conn.sendall(json.dumps(request).encode() + b"\n")
            with conn.makefile("rb") as stream:
                response = json.loads(stream.readline(65537))
        if "error" in response:
            e = response["error"]
            raise StorageError(e["code"], e["message"], e["status"])
        return response["result"]


class ControlHandler(socketserver.StreamRequestHandler):
    """Обслуживать ограниченный local control protocol от API UID/root."""

    def handle(self):
        """Проверить SO_PEERCRED, размер запроса и выполнить operation."""
        _, uid, _ = struct.unpack(
            "3i",
            self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12),
        )
        if uid not in (0, self.server.zfs.uid):
            return
        self.request.settimeout(10)
        try:
            raw = self.rfile.readline(65537)
            require(
                len(raw) <= 65536 and raw.endswith(b"\n"),
                "TooLarge",
                "Invalid control request",
            )
            result = {"result": self.server.zfs.execute(json.loads(raw))}
        except StorageError as error:
            result = {
                "error": {
                    "code": error.code,
                    "message": str(error),
                    "status": error.status,
                }
            }
        except Exception:
            emit("executor.failed", level="ERROR", code="ControlFailure", outcome_known=False)
            result = {
                "error": {
                    "code": "ControlFailure",
                    "message": "Control operation failed",
                    "status": 503,
                }
            }
        self.wfile.write(json.dumps(result).encode() + b"\n")


def main():
    """Запустить executor после проверки config ownership и mounts.

    Сначала загружаются managed encryption roots, затем datasets:
    clone может использовать ключ исходного dataset. Посторонние
    pools и произвольные клиентские key paths не обрабатываются.
    """
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    args = parser.parse_args()
    configure()
    config_path = Path(args.config)
    info = config_path.stat()
    require(
        info.st_uid == 0 and stat.S_IMODE(info.st_mode) & 0o022 == 0,
        "UnsafeConfig",
        "Executor config must be root-owned and not writable by group/others",
    )
    config = json.loads(config_path.read_text())
    zfs = ZFS(config)
    if zfs.exists(zfs.root):
        # Загружаем ключи только управляемых descendants Ocean.
        managed_names = []
        encryption_roots = set()
        for name in zfs.run(
            "list", "-H", "-r", "-o", "name", zfs.root
        ).splitlines():
            managed = zfs.run(
                "get", "-H", "-o", "value", "ocean:project-id", name
            )
            role = zfs.run("get", "-H", "-o", "value", "ocean:role", name)
            if managed == "-" or role not in ("project", "state"):
                continue
            managed_names.append(name)
            root = zfs.run("get", "-H", "-o", "value", "encryptionroot", name)
            if root != "-":
                require(
                    root.startswith(zfs.root + "/"),
                    "UnsafeKeyRoot",
                    "Unexpected encryption root",
                )
                encryption_roots.add(root)
        for root in sorted(encryption_roots):
            if (
                zfs.run("get", "-H", "-o", "value", "keystatus", root)
                == "unavailable"
            ):
                zfs.run("load-key", root)
        for name in managed_names:
            if zfs.run("get", "-H", "-o", "value", "mounted", name) == "no":
                zfs.run("mount", name)
    path = config.get("control_socket", "/run/ocean-zfs/control.sock")
    if os.path.exists(path):
        require(
            stat.S_ISSOCK(os.lstat(path).st_mode),
            "UnsafeSocket",
            "Socket path is occupied",
        )
        os.unlink(path)
    with socketserver.UnixStreamServer(path, ControlHandler) as server:
        server.zfs = zfs
        os.chown(path, 0, zfs.gid)
        os.chmod(path, 0o660)
        server.serve_forever()


if __name__ == "__main__":
    main()
