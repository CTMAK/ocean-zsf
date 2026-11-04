"""Проверять настоящий HTTPS/ZFS/FUSE/Docker путь на тестовом worker.

Запускать от root с временными Backend и Node credentials.
Создаются только именованные smoke/quota fixtures. Retained datasets
и snapshot остаются для осмотра; quota fixture удаляется явно.
Настоящие Codex/Claude/DeepSeek и их credentials не используются.
"""

import argparse
import base64
import json
import os
import subprocess
import sqlite3
import sys
import tempfile
import time
import uuid
from pathlib import Path

from ocean_zfs.client import Client
from ocean_zfs.errors import StorageError


def main():
    """Проверить сетевой filesystem, checkpoint, snapshots и quotas."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--backend-config", required=True)
    parser.add_argument("--node-config", required=True)
    parser.add_argument("--image", default="python:3.12-slim")
    args = parser.parse_args()
    backend_config = json.loads(Path(args.backend_config).read_text())
    node_config = json.loads(Path(args.node_config).read_text())
    backend = Client(**backend_config)
    node = Client(**node_config)
    project = "smoke-" + uuid.uuid4().hex[:12]
    session, generation, snapshot = (str(uuid.uuid4()) for _ in range(3))
    checks = []

    def passed(name):
        """Записать успешно завершённый сценарий без секретных payloads."""
        checks.append(name)
        print("PASS", name, flush=True)

    def denied(fn, code):
        """Проверить реальный отказ RPC с ожидаемым кодом ошибки."""
        try:
            fn()
        except StorageError as error:
            assert error.code == code, (code, error.code)
        else:
            raise AssertionError("Expected denial: " + code)

    backend.call("ready")
    passed("mTLS readiness and ZFS root")
    binding = backend.call(
        "project.create",
        project_id=project,
        owner_id="test-user",
        quotas={
            "live": 128 * 1024**2,
            "total": 256 * 1024**2,
            "state": 64 * 1024**2,
        },
    )
    assert binding["project"]["guid"] and binding["state"]["guid"]
    passed("separate project/state datasets and GUIDs")
    backend.call("file.mkdir", project_id=project, path="Backend/API")
    script = (
        b"from pathlib import Path\n"
        b"Path('result.txt').write_text('Ocean remote execution OK\\n')\n"
        b"print('executed on worker')\n"
    )
    backend.call(
        "file.write",
        project_id=project,
        path="Backend/API/app.py",
        content=base64.b64encode(script).decode(),
        expected_revision=None,
    )
    backend.call(
        "file.write",
        project_id=project,
        path="Frontend/secret",
        content=base64.b64encode(b"not visible").decode(),
        expected_revision=None,
    )
    backend.call(
        "file.write",
        project_id=project,
        path=".agents/shared/instructions.md",
        content=base64.b64encode(b"Ocean smoke instructions").decode(),
        expected_revision=None,
    )
    grant = backend.call(
        "grant.create",
        project_id=project,
        directory="Backend/API",
        session_id=session,
        native_session_id="smoke-native",
        agent_type="test",
        harness_version="smoke-1",
        node_cn="ocean-node-test",
        ttl_seconds=1800,
        config_paths=[".agents/shared/instructions.md"],
    )
    node.token = grant["token"]
    denied(lambda: node.call("project.get", project_id=project), "Forbidden")
    denied(
        lambda: node.call(
            "workspace.read",
            grant_id=grant["grant_id"],
            path="../../Frontend/secret",
        ),
        "InvalidPath",
    )
    denied(
        lambda: backend.call(
            "grant.create",
            project_id=project,
            directory="Backend",
            session_id=str(uuid.uuid4()),
            node_cn="ocean-node-test",
        ),
        "LockConflict",
    )
    passed("node cannot administer storage, escape scope or overlap locks")
    backend.call("grant.phase", grant_id=grant["grant_id"], phase="agent")
    process = None
    with tempfile.TemporaryDirectory(
        prefix="ocean-smoke-", dir="/run"
    ) as temporary:
        root = Path(temporary)
        mount = root / "workspace"
        mount.mkdir()
        configs, utilities, agent_state = (
            root / "config",
            root / "utilities",
            root / "state",
        )
        for directory in (configs, utilities, agent_state):
            directory.mkdir()
        for name, value in node.call(
            "grant.config", grant_id=grant["grant_id"]
        )["files"].items():
            target = configs / name.removeprefix(".agents/")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(base64.b64decode(value["content"]))
        config = root / "mount.json"
        config.write_text(
            json.dumps(
                {
                    **node_config,
                    "token": grant["token"],
                    "grant_id": grant["grant_id"],
                }
            )
        )
        config.chmod(0o600)
        log = open(root / "fuse.log", "w+")
        try:
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "ocean_zfs.mount",
                    "--config",
                    str(config),
                    "--allow-other",
                    str(mount),
                ],
                stdout=log,
                stderr=log,
            )
            for _ in range(100):
                if os.path.ismount(mount):
                    break
                if process.poll() is not None:
                    log.seek(0)
                    raise AssertionError("FUSE exited: " + log.read())
                time.sleep(0.1)
            assert os.path.ismount(mount), "FUSE mount timeout"
            assert (mount / "app.py").read_bytes() == script
            assert not (mount / "Frontend").exists()
            passed("remote FUSE mount only exposes selected directory")
            subprocess.run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--network",
                    "none",
                    "--cap-drop",
                    "ALL",
                    "--security-opt",
                    "no-new-privileges",
                    "--read-only",
                    "--tmpfs",
                    "/tmp",
                    "--env",
                    "PYTHONDONTWRITEBYTECODE=1",
                    "--mount",
                    f"type=bind,src={mount},dst=/workspace",
                    "--mount",
                    f"type=bind,src={configs},dst=/agent-config,readonly",
                    "--mount",
                    f"type=bind,src={utilities},dst=/utilities,readonly",
                    "--mount",
                    f"type=bind,src={agent_state},dst=/agent-state",
                    "--workdir",
                    "/workspace",
                    args.image,
                    "python",
                    "app.py",
                ],
                check=True,
                timeout=180,
            )
            result = backend.call(
                "file.read", project_id=project, path="Backend/API/result.txt"
            )
            assert (
                base64.b64decode(result["content"])
                == b"Ocean remote execution OK\n"
            )
            passed(
                (
                    "Docker process executes source and writes through FUSE "
                    "to real ZFS"
                )
            )
            subprocess.run(["git", "-C", str(mount), "init", "-q"], check=True)
            subprocess.run(
                ["git", "-C", str(mount), "add", "app.py"], check=True
            )
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(mount),
                    "-c",
                    "user.name=Ocean Test",
                    "-c",
                    "user.email=test@invalid",
                    "commit",
                    "-qm",
                    "test source",
                ],
                check=True,
            )
            subprocess.run(
                ["git", "-C", str(mount), "add", "result.txt"], check=True
            )
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(mount),
                    "-c",
                    "user.name=Ocean Test",
                    "-c",
                    "user.email=test@invalid",
                    "commit",
                    "-qm",
                    "test generated file",
                ],
                check=True,
            )
            passed("Git init, add and two commits through network filesystem")
        finally:
            if os.path.ismount(mount):
                subprocess.run(["fusermount3", "-u", str(mount)], check=True)
            if process is not None:
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    process.wait(timeout=10)
            log.close()
    with tempfile.TemporaryDirectory(prefix="ocean-state-") as temporary:
        state_db = Path(temporary) / "working.db"
        snapshot_db = Path(temporary) / "checkpoint.db"
        database = sqlite3.connect(state_db)
        database.execute("PRAGMA journal_mode=WAL")
        database.execute("CREATE TABLE messages (body TEXT)")
        database.execute("INSERT INTO messages VALUES ('native SQLite state')")
        database.commit()
        destination = sqlite3.connect(snapshot_db)
        database.backup(destination)
        destination.close()
        database.close()
        native = {
            "history.jsonl": base64.b64encode(
                b'{"message":"native checkpoint"}\n'
            ).decode(),
            "state.db": base64.b64encode(snapshot_db.read_bytes()).decode(),
        }
    node.call(
        "checkpoint.commit",
        grant_id=grant["grant_id"],
        generation_id=generation,
        expected_generation=None,
        consistency="quiesced",
        files=native,
    )
    backend.call("grant.revoke", grant_id=grant["grant_id"])
    denied(
        lambda: node.call("workspace.list", grant_id=grant["grant_id"]),
        "StaleGrant",
    )
    passed("durable checkpoint and stale grant fencing")
    resumed = backend.call(
        "grant.create",
        project_id=project,
        directory="Backend/API",
        session_id=session,
        node_cn="ocean-node-test",
    )
    node.token = resumed["token"]
    restored = node.call("checkpoint.restore", grant_id=resumed["grant_id"])
    assert restored["files"] == native and resumed["epoch"] > grant["epoch"]
    with tempfile.TemporaryDirectory(prefix="ocean-resume-") as temporary:
        restored_db = Path(temporary) / "state.db"
        restored_db.write_bytes(
            base64.b64decode(restored["files"]["state.db"])
        )
        database = sqlite3.connect(restored_db)
        try:
            assert (
                database.execute("PRAGMA integrity_check").fetchone()[0]
                == "ok"
            )
            assert (
                database.execute("SELECT body FROM messages").fetchone()[0]
                == "native SQLite state"
            )
        finally:
            database.close()
    backend.call("grant.revoke", grant_id=resumed["grant_id"])
    passed("JSONL and SQLite checkpoint restore under a new writer epoch")
    refs = backend.call(
        "snapshot.create", project_id=project, snapshot_id=snapshot
    )
    recovery = backend.call(
        "snapshot.clone",
        project_id=project,
        snapshot_id=snapshot,
        recovery_id="smoke-recovery-" + uuid.uuid4().hex[:12],
    )
    passed("paired ZFS snapshots and read-only recovery clone")
    quota_project = "quota-" + uuid.uuid4().hex[:12]
    backend.call(
        "project.create",
        project_id=quota_project,
        owner_id="test-user",
        quotas={"live": 1024**2, "total": 4 * 1024**2, "state": 1024**2},
    )
    revision = backend.call(
        "file.write",
        project_id=quota_project,
        path="keep",
        content=base64.b64encode(b"original").decode(),
        expected_revision=None,
    )["revision"]
    # Несжимаемые данные проверяют настоящую physical refquota.
    denied(
        lambda: backend.call(
            "file.write",
            project_id=quota_project,
            path="keep",
            content=base64.b64encode(os.urandom(2 * 1024**2)).decode(),
            expected_revision=revision,
        ),
        "QuotaExceeded",
    )
    assert (
        base64.b64decode(
            backend.call("file.read", project_id=quota_project, path="keep")[
                "content"
            ]
        )
        == b"original"
    )
    passed("real ZFS refquota rejects oversized write and preserves old file")
    backend.call("project.delete", project_id=quota_project)
    backend.call("project.undelete", project_id=quota_project)
    backend.call("project.delete", project_id=quota_project)
    removed = backend.call(
        "project.purge", project_id=quota_project, confirmation=quota_project
    )
    assert (
        removed["live_datasets_removed"]
        and not removed["external_backup_removed"]
    )
    passed(
        "soft delete, undelete and confirmed purge of disposable quota fixture"
    )
    print(
        json.dumps(
            {
                "project_id": project,
                "session_id": session,
                "snapshot_id": snapshot,
                "snapshots": refs,
                "recovery": recovery,
                "checks": checks,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
