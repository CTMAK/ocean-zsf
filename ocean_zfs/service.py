"""Управлять storage metadata, scoped grants и порядком записи.

Backend утверждает пользовательские права через доверенный mTLS CN.
Node работает только в пределах своего краткоживущего grant.
Одна Service владеет SQLite metadata; RLock сериализует mutations
с отзывом grant. Это не распределённая транзакция Backend и ZFS.
"""

import base64
import binascii
import fcntl
import hashlib
import json
import os
import secrets
import sqlite3
import threading
import time
import uuid
from contextlib import closing
from pathlib import Path

from .diagnostics import context, emit
from .changes import Changes
from .errors import StorageError, require
from .executor import identifier
from .files import MAX_FILE, Tree, parts


def decode(value):
    """Декодировать base64 payload, проверив лимиты до и после decode."""
    require(
        isinstance(value, str) and len(value) <= (MAX_FILE * 4 // 3 + 8),
        "TooLarge",
        "Invalid file payload",
        413,
    )
    try:
        data = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        raise StorageError("InvalidPayload", "Expected base64")
    require(len(data) <= MAX_FILE, "TooLarge", "File exceeds limit", 413)
    return data


def overlaps(a, b):
    """Проверить отношение предок/потомок по компонентам двух путей.

    Пустой путь обозначает корень. Строковый префикс здесь непригоден:
    Backend и Backend2 должны оставаться независимыми директориями.
    """
    a, b = parts(a, True), parts(b, True)
    return a[: len(b)] == b or b[: len(a)] == a


class Service:
    """Владеть metadata и обеспечивать единственного storage writer.

    Экземпляр удерживает process flock на БД и directory FDs grants.
    Перезапуск не возобновляет старые grants: Backend выдаёт новые.
    """

    def __init__(
        self,
        database,
        control,
        backend_cn="ocean-backend",
        clock=time.time,
        mount_check=os.path.ismount,
    ):
        """Открыть metadata, захватить authority lock и отозвать старые grants.

        mount_check по умолчанию проверяет настоящий mountpoint.
        Подмена проверки допускается в локальных тестах с FakeControl.
        """
        self.control, self.backend_cn, self.clock = control, backend_cn, clock
        self.database_path = Path(database)
        self.mount_check = mount_check
        self.instance_lock = open(str(database) + ".authority.lock", "a+b")
        try:
            fcntl.flock(
                self.instance_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB
            )
        except BaseException:
            self.instance_lock.close()
            raise RuntimeError(
                "Another storage authority owns this metadata database"
            ) from None
        self.lock = threading.RLock()
        self.db = sqlite3.connect(
            database, isolation_level=None, check_same_thread=False
        )
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(
            (
                "\n"
                "            CREATE TABLE IF NOT EXISTS projects (\n"
                "                id TEXT PRIMARY KEY, owner TEXT NOT NULL, "
                "status TEXT NOT NULL,\n"
                "                binding TEXT, policy TEXT NOT NULL);\n"
                "            CREATE TABLE IF NOT EXISTS sessions (\n"
                "                id TEXT PRIMARY KEY, project TEXT NOT NULL, "
                "directory TEXT NOT NULL,\n"
                "                native_id TEXT NOT NULL, agent TEXT NOT "
                "NULL, version TEXT NOT NULL,\n"
                "                epoch INTEGER NOT NULL, generation TEXT);\n"
                "            CREATE TABLE IF NOT EXISTS grants (\n"
                "                id TEXT PRIMARY KEY, session TEXT NOT NULL, "
                "node TEXT NOT NULL,\n"
                "                token_hash TEXT NOT NULL, expires REAL NOT "
                "NULL, active INTEGER NOT NULL,\n"
                "                phase TEXT NOT NULL);\n"
                "            CREATE TABLE IF NOT EXISTS generations (\n"
                "                id TEXT PRIMARY KEY, session TEXT NOT NULL, "
                "manifest TEXT NOT NULL);\n"
                "            CREATE TABLE IF NOT EXISTS snapshots (\n"
                "                id TEXT PRIMARY KEY, project TEXT NOT NULL, "
                "refs TEXT NOT NULL);\n"
                "        "
            )
        )
        os.chmod(database, 0o600)
        for suffix in ("-wal", "-shm"):
            if Path(str(database) + suffix).exists():
                os.chmod(str(database) + suffix, 0o600)
        self.db.execute("CREATE TABLE IF NOT EXISTS grant_operations (id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, grant_id TEXT NOT NULL, response TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS renew_operations (id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, grant_id TEXT NOT NULL, expires REAL NOT NULL)")
        self.changes = Changes(self.db, self.clock)
        # После restart старый writer не оживает: нужен новый grant.
        self.db.execute("UPDATE grants SET active=0")
        self.db.execute("UPDATE grant_operations SET response='{}'")
        emit("recovery.grants_fenced")
        self.grant_deadlines = {}
        self.roots = {}
        self.projections = {}

    def close(self):
        """Закрыть grant roots, SQLite и process authority lock."""
        with self.lock:
            for root in self.roots.values():
                root.close()
            self.roots.clear()
            self.projections.clear()
            self.db.close()
            self.instance_lock.close()

    def project(self, project_id):
        """Найти Ready project и проверить mounts обоих datasets.

        Если ZFS не смонтирован, запрещён fallback в пустой каталог
        системного диска: операция завершается StorageUnavailable.
        """
        identifier(project_id)
        p = self.db.execute(
            "SELECT * FROM projects WHERE id=?", (project_id,)
        ).fetchone()
        require(p is not None, "NotFound", "Project not found", 404)
        require(
            p["status"] == "ready", "NotReady", "Project is not ready", 409
        )
        binding = json.loads(p["binding"])
        require(
            all(
                self.mount_check(binding[role]["path"])
                for role in ("project", "state")
            ),
            "StorageUnavailable",
            "Project datasets are not mounted",
            503,
        )
        return p, binding

    def active(self, project_id):
        """Получить активные grants проекта вместе с их directory roots."""
        return self.db.execute(
            (
                "SELECT g.*, s.directory, s.project FROM grants g\n"
                "            JOIN sessions s ON s.id=g.session WHERE "
                "s.project=? AND g.active=1"
            ),
            (project_id,),
        ).fetchall()

    def expire(self):
        """Отозвать grants с истёкшим TTL под общей сериализацией."""
        for row in self.db.execute("SELECT id,expires FROM grants WHERE active=1").fetchall():
            if row["expires"] <= self.clock() or time.monotonic() >= self.grant_deadlines.get(row["id"], 0):
                self.revoke(row["id"])

    def revoke(self, grant):
        """Запретить grant в metadata и закрыть его pinned root.

        Вызывать под self.lock: успешный revoke не должен обгонять
        ещё выполняющуюся server mutation того же writer.
        """
        self.db.execute("UPDATE grants SET active=0 WHERE id=?", (grant,))
        self.db.execute("UPDATE grant_operations SET response='{}' WHERE grant_id=?", (grant,))
        self.grant_deadlines.pop(grant, None)
        emit("grant.fenced", grant_id=grant)
        root = self.roots.pop(grant, None)
        self.projections.pop(grant, None)
        if root:
            root.close()

    def grant(self, grant_id, cn, token):
        """Проверить TTL, Node CN, token и наличие pinned grant root."""
        row = self.db.execute(
            (
                "SELECT g.*, s.project, s.directory, s.epoch,\n"
                "            s.generation, s.native_id, s.agent, s.version "
                "FROM grants g JOIN sessions s ON g.session=s.id\n"
                "            WHERE g.id=? AND g.active=1"
            ),
            (grant_id,),
        ).fetchone()
        require(
            row is not None and row["expires"] > self.clock(),
            "StaleGrant",
            "Grant is revoked or expired",
            403,
        )
        require(
            cn == row["node"]
            and secrets.compare_digest(
                row["token_hash"], hashlib.sha256(token.encode()).hexdigest()
            ),
            "Forbidden",
            "Grant identity mismatch",
            403,
        )
        require(
            grant_id in self.roots,
            "StaleGrant",
            "Grant requires reauthorization",
            403,
        )
        return row

    def backend(self, cn):
        """Потребовать привилегированную идентичность Backend."""
        require(
            cn == self.backend_cn,
            "Forbidden",
            "Backend certificate required",
            403,
        )

    def request(self, cn, operation, data, token="", trace_id=None, operation_id=None):
        started = time.monotonic()
        ctx = context.set({k: data.get(k) for k in ("operation_id", "project_id", "session_id", "grant_id", "epoch")} if isinstance(data, dict) else {})
        try:
            if operation_id is not None:
                self.operation_id(operation_id)
                context.set({**context.get(), "operation_id": operation_id})
            if trace_id is not None:
                require(self.canonical_uuid(trace_id),
                        "InvalidTrace", "Canonical UUID required")
                context.set({**context.get(), "trace_id": trace_id})
            result = self._request(cn, operation, data, token)
            event = operation if operation in {"grant.create", "grant.result", "grant.renew", "grant.revoke", "grant.phase", "checkpoint.commit", "checkpoint.restore"} else "rpc.completed"
            emit(event, duration=time.monotonic()-started, result="success",
                 repeat="monitor.probe" if operation == "workspace.stat" and not context.get().get("operation_id") else None)
            return result
        except Exception as error:
            emit("rpc.failed", level="ERROR", duration=time.monotonic()-started,
                 code=error.code if isinstance(error, StorageError) else "InternalError",
                 outcome_known=False,
                 repeat="monitor.probe.failed" if operation == "workspace.stat" and not context.get().get("operation_id") else None)
            raise
        finally:
            context.reset(ctx)

    def _request(self, cn, operation, data, token=""):
        """Авторизовать и выполнить одну storage operation под RLock.

        Args:
            cn: Common Name проверенного клиентского TLS-сертификата.
            operation: Имя RPC, а не shell-команда или системный путь.
            data: JSON object с параметрами операции.
            token: Bearer token для Node grant; Backend его не
            использует.

        Node разрешены workspace, config projection и checkpoint RPC.
        Административные операции требуют Backend CN. Writer phases
        и hierarchical locks проверяются до фактической записи.
        """
        require(
            isinstance(data, dict), "InvalidRequest", "JSON object required"
        )
        # Общая блокировка не даёт revoke ACK обогнать старую запись.
        # Смена writer phase также проходит через этот барьер.
        with self.lock:
            self.expire()
            if operation == "live":
                return {"status": "up", "version": "0.1.0"}
            if (
                operation in ("grant.config", "grant.lease")
                or operation.startswith("workspace.")
                or operation.startswith("checkpoint.")
            ):
                grant = self.grant(data.get("grant_id"), cn, token)
                context.set({**context.get(), "project_id": grant["project"],
                             "session_id": grant["session"], "epoch": grant["epoch"]})
                if operation == "grant.lease":
                    return {"grant_id": grant["id"], "session_id": grant["session"],
                            "project_id": grant["project"], "epoch": grant["epoch"],
                            "expires_at": grant["expires"],
                            "remaining_seconds": max(0, min(grant["expires"] - self.clock(),
                                self.grant_deadlines[grant["id"]] - time.monotonic()))}
                if operation == "grant.config":
                    return {"files": self.projections[grant["id"]]}
                if operation.startswith("checkpoint."):
                    return self.checkpoint(operation, grant, data)
                path = data.get("path", "")
                components = parts(path, True)
                require(
                    ".agents" not in components,
                    "Forbidden",
                    "Configuration is delivered separately from workspace",
                    403,
                )
                if operation in ("workspace.rename", "workspace.remove"):
                    require(
                        path != "",
                        "Forbidden",
                        "Cannot modify grant root",
                        403,
                    )
                return self.tracked_files(operation.split(".", 1)[1],
                    self.roots[grant["id"]], data, grant["phase"] == "agent",
                    grant["project"], prefix=grant["directory"], source="agent",
                    session=grant["session"])
            self.backend(cn)
            if operation == "ready":
                require(
                    self.control.execute({"operation": "health"})["available"],
                    "NotReady",
                    "ZFS dataset root unavailable",
                    503,
                )
                return {"status": "ready", "capabilities": {"file_changes": "cursor-v1"}}
            if operation == "project.list":
                return {
                    "projects": [
                        dict(row)
                        for row in self.db.execute(
                            "SELECT id,owner,status FROM projects ORDER BY id"
                        )
                    ]
                }
            if operation == "backup.prepare":
                return self.prepare_backup(data)
            if operation == "project.create":
                return self.create(data)
            if operation in (
                "project.delete",
                "project.undelete",
                "project.purge",
            ):
                project = identifier(data["project_id"])
                p = self.db.execute(
                    "SELECT * FROM projects WHERE id=?", (project,)
                ).fetchone()
                require(p is not None, "NotFound", "Project not found", 404)
                require(
                    not self.active(project),
                    "LockConflict",
                    "Revoke grants first",
                    409,
                )
                if operation == "project.delete":
                    require(
                        p["status"] in ("ready", "trash"),
                        "Conflict",
                        "Invalid lifecycle state",
                        409,
                    )
                    self.db.execute(
                        "UPDATE projects SET status='trash' WHERE id=?",
                        (project,),
                    )
                    return {"status": "trash"}
                if operation == "project.undelete":
                    require(
                        p["status"] == "trash",
                        "Conflict",
                        "Project is not in trash",
                        409,
                    )
                    self.db.execute(
                        "UPDATE projects SET status='ready' WHERE id=?",
                        (project,),
                    )
                    return {"status": "ready"}
                require(
                    p["status"] in ("trash", "purging", "purged"),
                    "Conflict",
                    "Soft-delete first",
                    409,
                )
                require(
                    data.get("confirmation") == project,
                    "ConfirmationRequired",
                    "Confirm project ID",
                )
                self.db.execute(
                    "UPDATE projects SET status='purging' WHERE id=?",
                    (project,),
                )
                result = self.control.execute(
                    {
                        "operation": "purge",
                        "project_id": project,
                        "owner_id": p["owner"],
                        "confirmation": project,
                    }
                )
                self.db.execute(
                    "UPDATE projects SET status='purged' WHERE id=?",
                    (project,),
                )
                return result
            if operation == "project.get":
                p, binding = self.project(data["project_id"])
                return {
                    "project_id": p["id"],
                    "owner_id": p["owner"],
                    "status": p["status"],
                    "binding": binding,
                }
            if operation == "grant.result":
                return self.grant_result(data["operation_id"])
            if operation == "grant.create":
                op = data.get("operation_id")
                if op is not None:
                    self.operation_id(op)
                    row = self.db.execute("SELECT fingerprint FROM grant_operations WHERE id=?", (op,)).fetchone()
                    if row:
                        require(row[0] == self.fingerprint(data), "OperationConflict", "ID payload mismatch", 409)
                        emit("grant.retry")
                        return self.grant_result(op)
                return self.create_grant(data)
            if operation in ("grant.revoke", "grant.phase", "grant.renew"):
                grant_id = data["grant_id"]
                row = self.db.execute(
                    "SELECT * FROM grants WHERE id=? AND active=1", (grant_id,)
                ).fetchone()
                if operation == "grant.revoke":
                    self.revoke(grant_id)
                    return {"fenced": True}
                require(
                    row is not None, "StaleGrant", "Grant is not active", 409
                )
                if operation == "grant.phase":
                    phase = data["phase"]
                    require(
                        phase in ("browser", "agent"),
                        "InvalidPhase",
                        "Invalid writer phase",
                    )
                    self.db.execute(
                        "UPDATE grants SET phase=? WHERE id=?",
                        (phase, grant_id),
                    )
                    emit("writer.phase", grant_id=grant_id, phase=phase)
                    return {"phase": phase}
                op = data.get("operation_id")
                if op is not None:
                    self.operation_id(op)
                    require(data.get("session_id") == row["session"] and
                            data.get("epoch") == self.db.execute("SELECT epoch FROM sessions WHERE id=?", (row["session"],)).fetchone()[0],
                            "EpochConflict", "Renew binding mismatch", 409)
                    old = self.db.execute("SELECT * FROM renew_operations WHERE id=?", (op,)).fetchone()
                    if old:
                        require(old["fingerprint"] == self.fingerprint(data), "OperationConflict", "ID payload mismatch", 409)
                        return {"expires_at": old["expires"]}
                ttl = self.ttl(data)
                deadline = time.monotonic() + ttl
                expires = self.clock() + ttl
                try:
                    self.db.execute("BEGIN IMMEDIATE")
                    self.db.execute(
                        "UPDATE grants SET expires=? WHERE id=?",
                        (expires, grant_id),
                    )
                    if op is not None:
                        self.db.execute("INSERT INTO renew_operations VALUES(?,?,?,?)", (op, self.fingerprint(data), grant_id, expires))
                    self.db.execute("COMMIT")
                except BaseException:
                    if self.db.in_transaction:
                        self.db.execute("ROLLBACK")
                    raise
                self.grant_deadlines[grant_id] = deadline
                emit("grant.renewed", grant_id=grant_id)
                return {"expires_at": expires}
            if operation in {"changes.read", "files.manifest", "snapshot.list"}:
                p, binding = self.project(data["project_id"])
                if operation == "changes.read":
                    return self.changes.read(p["id"], data)
                if operation == "snapshot.list":
                    return {"head": self.changes.head(p["id"]), "snapshots": [
                        {"id": r["id"], "cursor": r["cursor"], "created_at": r["created"]}
                        for r in self.db.execute("SELECT m.* FROM snapshot_marks m JOIN snapshots s ON s.id=m.id WHERE m.project=? ORDER BY m.created DESC,m.id DESC LIMIT 100", (p["id"],))]}
                with Tree(binding["project"]["path"]) as tree:
                    return self.changes.manifest(p["id"], tree)
            if operation.startswith("file."):
                p, binding = self.project(data["project_id"])
                path = data.get("path", "")
                action = operation.split(".", 1)[1]
                parts(path, True)
                for grant in self.active(p["id"]):
                    if action in ("rename", "remove", "mkdir"):
                        require(
                            not overlaps(path, grant["directory"]),
                            "LockConflict",
                            "Topology change intersects active grant",
                            409,
                        )
                        if action == "rename":
                            require(
                                not overlaps(
                                    data["target"], grant["directory"]
                                ),
                                "LockConflict",
                                "Target intersects active grant",
                                409,
                            )
                    if (
                        action not in ("read", "list", "stat")
                        and grant["phase"] == "agent"
                    ):
                        require(
                            not overlaps(path, grant["directory"]),
                            "LockConflict",
                            "Agent owns writer phase",
                            409,
                        )
                with Tree(binding["project"]["path"]) as tree:
                    return self.tracked_files(action, tree, data, True, p["id"], source="backend")
            if operation == "snapshot.create":
                p, _ = self.project(data["project_id"])
                require(
                    not self.active(p["id"]),
                    "LockConflict",
                    "Revoke grants before a consistent snapshot",
                    409,
                )
                head = self.changes.head(p["id"])
                snap_id = str(uuid.UUID(data["snapshot_id"]))
                row = self.db.execute("SELECT * FROM snapshots WHERE id=?", (snap_id,)).fetchone()
                if row:
                    require(row["project"] == p["id"], "Conflict", "Snapshot ID already used", 409)
                    return json.loads(row["refs"])
                mark = self.db.execute("SELECT * FROM snapshot_marks WHERE id=?", (snap_id,)).fetchone()
                require(not mark or mark["project"] == p["id"], "Conflict", "Snapshot ID already used", 409)
                if data.get("skip_unchanged") and not mark:
                    latest = self.db.execute("SELECT m.cursor FROM snapshot_marks m JOIN snapshots s ON s.id=m.id WHERE m.project=? ORDER BY m.created DESC,m.rowid DESC LIMIT 1", (p["id"],)).fetchone()
                    if latest and latest["cursor"] == head:
                        return {"skipped": True, "cursor": head}
                # Persist before ZFS: after an interrupted attempt this is a safe
                # lower bound, never a later cursor falsely covering unsnapped writes.
                self.db.execute("INSERT OR IGNORE INTO snapshot_marks VALUES(?,?,?,?)",
                    (snap_id, p["id"], head, self.clock()))
                refs = self.control.execute(
                    {
                        "operation": "snapshot",
                        "owner_id": p["owner"],
                        "project_id": p["id"],
                        "snapshot": "ocean-" + uuid.UUID(snap_id).hex,
                    }
                )
                self.db.execute(
                    "INSERT INTO snapshots VALUES(?,?,?)",
                    (snap_id, p["id"], json.dumps(refs)),
                )
                return refs
            if operation == "snapshot.clone":
                p, _ = self.project(data["project_id"])
                snap_id = str(uuid.UUID(data["snapshot_id"]))
                row = self.db.execute(
                    "SELECT * FROM snapshots WHERE id=? AND project=?",
                    (snap_id, p["id"]),
                ).fetchone()
                require(row is not None, "NotFound", "Snapshot not found", 404)
                return self.control.execute(
                    {
                        "operation": "clone",
                        "owner_id": p["owner"],
                        "project_id": p["id"],
                        "snapshot": "ocean-" + uuid.UUID(snap_id).hex,
                        "recovery_id": identifier(data["recovery_id"]),
                    }
                )
            if operation == "snapshot.delete":
                p, _ = self.project(data["project_id"])
                snap_id = str(uuid.UUID(data["snapshot_id"]))
                require(
                    data.get("confirmation") == snap_id,
                    "ConfirmationRequired",
                    "Confirm snapshot ID",
                )
                row = self.db.execute(
                    "SELECT * FROM snapshots WHERE id=? AND project=?",
                    (snap_id, p["id"]),
                ).fetchone()
                if row is None:
                    return {"deleted": True}
                result = self.control.execute(
                    {
                        "operation": "snapshot-delete",
                        "owner_id": p["owner"],
                        "project_id": p["id"],
                        "snapshot": "ocean-" + uuid.UUID(snap_id).hex,
                    }
                )
                self.db.execute("DELETE FROM snapshots WHERE id=?", (snap_id,))
                self.db.execute("DELETE FROM snapshot_marks WHERE id=?", (snap_id,))
                return result
            raise StorageError("NotFound", "Unknown operation", 404)

    @staticmethod
    def ttl(data):
        """Проверить срок grant: целое число от 1 до 3600 секунд."""
        value = data.get("ttl_seconds", 300)
        require(
            type(value) is int and 1 <= value <= 3600,
            "InvalidTTL",
            "TTL must be 1..3600 seconds",
        )
        return value

    def create(self, data):
        """Создать datasets и структуру проекта с повторяемым provisioning.

        Project ID привязан к owner и quota policy. Неполный
        provisioning
        повторяется с теми же параметрами; удалённые ID не
        переиспользуются.
        Ready публикуется после структуры и baseline snapshot pair.
        """
        project, owner = (
            identifier(data["project_id"]),
            identifier(data["owner_id"]),
        )
        quotas = data.get("quotas")
        require(
            isinstance(quotas, dict)
            and set(quotas) == {"live", "total", "state"},
            "InvalidQuota",
            "Explicit live, total and state quotas are required",
        )
        require(
            all(
                type(quotas[k]) is int and 1024**2 <= quotas[k] <= 2**50
                for k in quotas
            )
            and quotas["total"] >= quotas["live"],
            "InvalidQuota",
            "Invalid quota byte counts",
        )
        policy = json.dumps(quotas, sort_keys=True)
        existing = self.db.execute(
            "SELECT * FROM projects WHERE id=?", (project,)
        ).fetchone()
        if existing:
            require(
                existing["owner"] == owner and existing["policy"] == policy,
                "Conflict",
                "Project ID has different owner or quotas",
                409,
            )
            if existing["status"] == "ready":
                return json.loads(existing["binding"])
            require(
                existing["status"] == "provisioning",
                "Conflict",
                "Deleted project IDs cannot be recreated",
                409,
            )
        else:
            self.db.execute(
                "INSERT INTO projects VALUES(?,?,'provisioning',NULL,?)",
                (project, owner, policy),
            )
        binding = self.control.execute(
            {
                "operation": "create",
                "project_id": project,
                "owner_id": owner,
                "quotas": data["quotas"],
            }
        )
        # Достраиваем структуру после прерванного provisioning.
        base = Path(binding["project"]["path"])
        for suffix in (
            "Backend",
            "Frontend",
            "docs",
            ".agents/codex",
            ".agents/claude",
            ".agents/deepseek",
            ".agents/shared",
            ".agents/utilities",
        ):
            (base / suffix).mkdir(mode=0o700, parents=True, exist_ok=True)
        initial = uuid.uuid5(
            uuid.NAMESPACE_URL, "ocean:initial:" + owner + ":" + project
        )
        refs = self.control.execute(
            {
                "operation": "snapshot",
                "owner_id": owner,
                "project_id": project,
                "snapshot": "ocean-" + initial.hex,
            }
        )
        self.db.execute(
            "INSERT OR IGNORE INTO snapshots VALUES(?,?,?)",
            (str(initial), project, json.dumps(refs)),
        )
        self.db.execute(
            "UPDATE projects SET status='ready',binding=? WHERE id=?",
            (json.dumps(binding), project),
        )
        return binding

    def create_grant(self, data):
        """Захватить directory scope и выдать grant с новым session epoch.

        Пересекающиеся директории конфликтуют на весь lifetime grant.
        Конфиги читаются по explicit allowlist и закрепляются в памяти;
        Node не получает произвольного доступа к .agents проекта.
        """
        p, binding = self.project(data["project_id"])
        directory = data.get("directory", "")
        parts(directory, True)
        require(
            ".agents" not in parts(directory, True),
            "Forbidden",
            "Cannot grant configuration tree",
            403,
        )
        session = str(uuid.UUID(data["session_id"]))
        node = data["node_cn"]
        require(
            isinstance(node, str)
            and node.startswith("ocean-node-")
            and len(node) <= 100,
            "InvalidNode",
            "Expected ocean-node-* certificate CN",
        )
        for active in self.active(p["id"]):
            require(
                not overlaps(directory, active["directory"]),
                "LockConflict",
                "Directory intersects an active session",
                409,
            )
        previous = self.db.execute(
            "SELECT * FROM sessions WHERE id=?", (session,)
        ).fetchone()
        if previous:
            require(
                previous["project"] == p["id"]
                and previous["directory"] == directory,
                "Conflict",
                "Session binding is immutable",
                409,
            )
            require(
                not self.db.execute(
                    "SELECT 1 FROM grants WHERE session=? AND active=1",
                    (session,),
                ).fetchone(),
                "LockConflict",
                "Session already active",
                409,
            )
        ttl = self.ttl(data)
        configuration = {}
        config_paths = data.get("config_paths", [])
        require(
            isinstance(config_paths, list) and len(config_paths) <= 256,
            "InvalidConfig",
            "Configuration allowlist must contain at most 256 files",
        )
        total = 0
        with Tree(binding["project"]["path"]) as root:
            for path in config_paths:
                segments = parts(path)
                require(
                    len(segments) >= 3
                    and segments[0] == ".agents"
                    and segments[1]
                    in ("codex", "claude", "deepseek", "shared", "utilities"),
                    "InvalidConfig",
                    "Only explicit .agents files can be projected",
                )
                content, revision = root.read(path)
                total += len(content)
                require(
                    total <= MAX_FILE,
                    "TooLarge",
                    "Configuration projection exceeds limit",
                    413,
                )
                configuration[path] = {
                    "content": base64.b64encode(content).decode(),
                    "revision": revision,
                }
            pinned = root.subtree(directory)
        epoch = previous["epoch"] + 1 if previous else 1
        grant_id, token = uuid.uuid4().hex, secrets.token_urlsafe(32)
        deadline = time.monotonic() + ttl
        expires = self.clock() + ttl
        try:
            self.db.execute("BEGIN IMMEDIATE")
            if previous:
                self.db.execute(
                    "UPDATE sessions SET epoch=? WHERE id=?", (epoch, session)
                )
            else:
                for key in (
                    "native_session_id",
                    "agent_type",
                    "harness_version",
                ):
                    require(
                        isinstance(data.get(key), str)
                        and 0 < len(data[key]) <= 512,
                        "InvalidSession",
                        "Missing native session metadata",
                    )
                self.db.execute(
                    "INSERT INTO sessions VALUES(?,?,?,?,?,?,?,NULL)",
                    (
                        session,
                        p["id"],
                        directory,
                        data["native_session_id"],
                        data["agent_type"],
                        data["harness_version"],
                        epoch,
                    ),
                )
            self.db.execute(
                "INSERT INTO grants VALUES(?,?,?,?,?,1,'browser')",
                (
                    grant_id,
                    session,
                    node,
                    hashlib.sha256(token.encode()).hexdigest(),
                    expires,
                ),
            )
            response = {"grant_id": grant_id, "token": token, "epoch": epoch,
                        "expires_at": expires, "generation": previous["generation"] if previous else None}
            if data.get("operation_id") is not None:
                self.db.execute("INSERT INTO grant_operations VALUES(?,?,?,?)",
                    (data["operation_id"], self.fingerprint(data), grant_id, json.dumps(response)))
            self.db.execute("COMMIT")
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            pinned.close()
            raise
        self.roots[grant_id] = pinned
        self.projections[grant_id] = configuration
        self.grant_deadlines[grant_id] = deadline
        emit("grant.created", grant_id=grant_id, epoch=epoch)
        return response

    @staticmethod
    def canonical_uuid(value):
        try:
            return isinstance(value, str) and str(uuid.UUID(value)) == value
        except ValueError:
            return False

    @staticmethod
    def operation_id(value):
        require(Service.canonical_uuid(value),
                "InvalidOperationID", "Canonical UUID required")

    @staticmethod
    def fingerprint(data):
        return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def grant_result(self, operation_id):
        self.operation_id(operation_id)
        row = self.db.execute("SELECT * FROM grant_operations WHERE id=?", (operation_id,)).fetchone()
        require(row is not None, "OperationNotFound", "Unknown operation", 404)
        grant = self.db.execute("SELECT active,expires FROM grants WHERE id=?", (row["grant_id"],)).fetchone()
        require(grant is not None and grant["active"] and grant["expires"] > self.clock()
                and row["grant_id"] in self.roots,
                "GrantUnavailable", "Grant fenced or expired; token cannot be reissued", 409)
        return json.loads(row["response"])

    def tracked_files(self, action, tree, data, can_write, project, prefix="", source="backend", session=None):
        if action not in {"write", "mkdir", "remove", "rename", "chmod", "utimens"}:
            return self.files(action, tree, data, can_write)
        require(can_write, "WriterPhase", "Agent writer phase is not active", 409)
        path = data.get("path", "")
        parts(path, True)
        event = {"action": action, "path": (prefix + "/" if prefix else "") + path,
                 "source": source}
        if session:
            event["session_id"] = session
        if action == "rename":
            parts(data["target"])
            event["target"] = (prefix + "/" if prefix else "") + data["target"]
        def mutate():
            result = self.files(action, tree, data, can_write)
            if action != "remove":
                stat = tree.stat(data["target"] if action == "rename" else path)
                event.update(kind=stat["type"], size=stat["size"],
                    version=f"{stat['inode']}:{stat['size']}:{stat['mtime_ns']}:{stat['mode']}")
            return result
        return self.changes.mutate(project, event, mutate)

    @staticmethod
    def files(action, tree, data, can_write):
        """Выполнить разрешённую файловую операцию в переданном Tree.

        can_write определяется ролью и текущей writer phase вызывающего.
        Новая запись требует expected_revision=None; существующая —
        SHA-256.
        """
        path = data.get("path", "")
        if action == "stat":
            return tree.stat(path)
        if action == "list":
            return {"entries": [n for n in tree.list(path) if n != ".agents"]}
        if action == "read":
            content, revision = tree.read(path)
            return {
                "content": base64.b64encode(content).decode(),
                "revision": revision,
            }
        require(
            can_write, "WriterPhase", "Agent writer phase is not active", 409
        )
        if action == "write":
            require(
                "expected_revision" in data,
                "PreconditionRequired",
                "Expected revision is required",
                428,
            )
            mode = data.get("mode")
            require(
                mode is None or type(mode) is int and 0 <= mode <= 0o777,
                "InvalidMode",
                "Only ordinary Unix permissions are supported",
            )
            return {
                "revision": tree.write(
                    path,
                    decode(data["content"]),
                    data["expected_revision"],
                    mode,
                )
            }
        if action == "mkdir":
            tree.mkdir(path)
        elif action == "remove":
            tree.remove(path, data.get("expected_revision"))
        elif action == "rename":
            require(
                ".agents" not in parts(data["target"]),
                "Forbidden",
                "Reserved target",
                403,
            )
            tree.rename(
                path, data["target"], data.get("expected_target_revision")
            )
        elif action == "chmod":
            mode = data.get("mode")
            require(
                type(mode) is int and 0 <= mode <= 0o777,
                "InvalidMode",
                "Invalid mode",
            )
            tree.chmod(path, mode)
        elif action == "utimens":
            times = data.get("times_ns")
            require(
                isinstance(times, list)
                and len(times) == 2
                and all(type(t) is int and 0 <= t < 2**63 for t in times),
                "InvalidTime",
                "Invalid timestamp pair",
            )
            tree.utimens(path, tuple(times))
        else:
            raise StorageError("NotFound", "Unknown file operation", 404)
        return {"ok": True}

    def checkpoint(self, operation, grant, data):
        """Опубликовать либо восстановить committed поколение native state.

        Node обязан заранее quiesce writers. Сначала fsync и atomic
        rename,
        затем metadata commit. При retry orphan проверяется по manifest
        и hashes; старое поколение не заменяется неподтверждённым
        upload.
        """
        session = grant["session"]
        _, binding = self.project(grant["project"])
        base = Path(binding["state"]["path"]) / session
        generations = base / "generations"
        if operation == "checkpoint.restore":
            generation = grant["generation"]
            if generation is None:
                return {"generation": None, "files": {}}
            row = self.db.execute(
                "SELECT manifest FROM generations WHERE id=? AND session=?",
                (generation, session),
            ).fetchone()
            require(
                row is not None,
                "CorruptState",
                "Committed manifest missing",
                503,
            )
            manifest = json.loads(row["manifest"])
            files = {}
            with Tree(generations / generation) as tree:
                for name, digest in manifest["files"].items():
                    content, actual = tree.read("native-state/" + name)
                    require(
                        actual == digest,
                        "CorruptState",
                        "Checkpoint checksum mismatch",
                        503,
                    )
                    files[name] = base64.b64encode(content).decode()
            return {
                "generation": generation,
                "manifest": manifest,
                "files": files,
            }
        require(
            operation == "checkpoint.commit",
            "NotFound",
            "Unknown checkpoint operation",
            404,
        )
        generation = str(uuid.UUID(data["generation_id"]))
        files = data.get("files")
        require(
            isinstance(files, dict) and 1 <= len(files) <= 1000,
            "InvalidCheckpoint",
            "Checkpoint must have 1..1000 files",
        )
        require(
            data.get("consistency") == "quiesced",
            "InvalidCheckpoint",
            "Only quiesced checkpoints are supported",
        )
        decoded = {}
        for name, content in files.items():
            parts(name)
            require(
                name != "manifest.json",
                "InvalidCheckpoint",
                "Reserved filename",
            )
            decoded[name] = decode(content)
        require(
            sum(map(len, decoded.values())) <= MAX_FILE,
            "TooLarge",
            "Checkpoint exceeds limit",
            413,
        )
        manifest = {
            "session_id": session,
            "epoch": grant["epoch"],
            "generation": generation,
            "native_session_id": grant["native_id"],
            "agent_type": grant["agent"],
            "harness_version": grant["version"],
            "consistency": "quiesced",
            "files": {
                n: hashlib.sha256(v).hexdigest() for n, v in decoded.items()
            },
        }
        existing = self.db.execute(
            "SELECT manifest FROM generations WHERE id=?", (generation,)
        ).fetchone()
        if existing:
            require(
                json.loads(existing["manifest"]) == manifest
                and grant["generation"] == generation,
                "Conflict",
                "Generation ID already used or superseded",
                409,
            )
            emit("checkpoint.durable_ack", session_id=session, generation=generation, durable=True)
            return {"generation": generation, "durable": True}
        require(
            data.get("expected_generation") == grant["generation"],
            "RevisionConflict",
            "Current checkpoint changed",
            409,
        )
        generations.mkdir(mode=0o700, parents=True, exist_ok=True)
        destination = generations / generation
        if destination.exists():
            # Rename мог завершиться до падения metadata commit.
            # Перед публикацией сверяем manifest и все hashes.
            with Tree(destination) as tree:
                saved = json.loads(tree.read("manifest.json")[0])
                require(
                    saved == manifest,
                    "Conflict",
                    "Orphan generation differs",
                    409,
                )
                for name, digest in manifest["files"].items():
                    require(
                        tree.read("native-state/" + name)[1] == digest,
                        "CorruptState",
                        "Orphan generation checksum mismatch",
                        503,
                    )
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self.db.execute(
                    "INSERT INTO generations VALUES(?,?,?)",
                    (generation, session, json.dumps(manifest)),
                )
                self.db.execute(
                    "UPDATE sessions SET generation=? WHERE id=? AND epoch=?",
                    (generation, session, grant["epoch"]),
                )
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            emit("checkpoint.durable_ack", session_id=session, generation=generation, durable=True)
            return {"generation": generation, "durable": True}
        incoming = base / ("incoming-" + uuid.uuid4().hex)
        incoming.mkdir(mode=0o700)
        # Неполный upload не становится current. Orphans пока удаляет
        # оператор: автоматический GC в прототипе отсутствует.
        for name, content in decoded.items():
            path = incoming / "native-state" / name
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with open(path, "xb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
        with open(incoming / "manifest.json", "x") as stream:
            json.dump(manifest, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        for directory, _, _ in os.walk(incoming, topdown=False):
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        os.rename(incoming, generations / generation)
        for directory in (generations, base, base.parent):
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        try:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute(
                "INSERT INTO generations VALUES(?,?,?)",
                (generation, session, json.dumps(manifest)),
            )
            self.db.execute(
                "UPDATE sessions SET generation=? WHERE id=? AND epoch=?",
                (generation, session, grant["epoch"]),
            )
            self.db.execute("COMMIT")
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise
        emit("checkpoint.durable_ack", session_id=session, generation=generation, durable=True)
        return {"generation": generation, "durable": True}

    def prepare_backup(self, data):
        """Подготовить snapshot pairs и metadata copy без active grants.

        Операция выполняется под server lock. Файлы проекта и последние
        committed session states сохраняются вместе с metadata, но не
        с ключами шифрования и не с памятью работающих процессов.
        """
        backup_id = str(uuid.UUID(data["backup_id"]))
        require(
            not self.db.execute(
                "SELECT 1 FROM grants WHERE active=1"
            ).fetchone(),
            "LockConflict",
            "Revoke all grants before preparing a consistent backup",
            409,
        )
        directory = self.database_path.parent / "backups" / backup_id
        if (directory / "catalog.json").exists():
            return json.loads((directory / "catalog.json").read_text())
        catalog = {
            "backup_id": backup_id,
            "created_at": self.clock(),
            "projects": [],
            ("consistency"): (
                "API-quiesced files and latest committed session states"
            ),
            "keys_included": False,
        }
        for p in self.db.execute(
            "SELECT * FROM projects WHERE status IN ('ready','trash')"
        ).fetchall():
            snapshot_id = uuid.uuid5(uuid.UUID(backup_id), p["id"])
            refs = self.control.execute(
                {
                    "operation": "snapshot",
                    "owner_id": p["owner"],
                    "project_id": p["id"],
                    "snapshot": "ocean-" + snapshot_id.hex,
                }
            )
            catalog["projects"].append(
                {
                    "project_id": p["id"],
                    "owner_id": p["owner"],
                    "snapshots": refs,
                }
            )
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = directory / "metadata.sqlite3.tmp"
        with closing(sqlite3.connect(temporary)) as destination:
            self.db.backup(destination)
        os.replace(temporary, directory / "metadata.sqlite3")
        # Metadata лежит на системном диске; её копия нужна вместе
        # с ZFS streams для восстановления bindings и session refs.
        for name in ("metadata.sqlite3",):
            fd = os.open(directory / name, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        catalog["metadata_file"] = str(directory / "metadata.sqlite3")
        temp_catalog = directory / "catalog.json.tmp"
        with open(temp_catalog, "w") as stream:
            json.dump(catalog, stream, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_catalog, directory / "catalog.json")
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        return catalog
