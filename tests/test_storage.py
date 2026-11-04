"""Проверять storage policy на локальной FS без настоящего OpenZFS.

FakeControl не моделирует ZFS durability, quotas, encryption и mounts.
Эти свойства проверяются отдельным smoke test на виртуальных машинах.
"""

import base64
import json
import os
import tempfile
import unittest
import uuid
from pathlib import Path

from ocean_zfs.errors import StorageError
from ocean_zfs.files import Tree
from ocean_zfs.service import Service


def encoded(value):
    """Подготовить base64 file payload для тестового RPC."""
    return base64.b64encode(value).decode()


class FakeControl:
    """Подменять только control boundary локальными тестовыми каталогами."""

    def __init__(self, base):
        """Сохранить isolated temp root и журнал контрольных вызовов."""
        self.base = Path(base)
        self.calls = []

    def execute(self, data):
        """Вернуть тестовые bindings/refs без вызова zfs или mounts."""
        self.calls.append(data)
        if data["operation"] == "health":
            return {"available": True}
        if data["operation"] == "snapshot":
            return {
                role: f"test/{role}@{data['snapshot']}"
                for role in ("project", "state")
            }
        result = {}
        for role in ("project", "state"):
            path = self.base / role / data["project_id"]
            path.mkdir(parents=True, exist_ok=True)
            result[role] = {
                "dataset": f"fake/{role}/{data['project_id']}",
                "guid": role,
                "path": str(path),
            }
        return result


class StorageTests(unittest.TestCase):
    """Проверять реальные Service/Tree с подменённым ZFS executor."""

    def setUp(self):
        """Создать isolated authority и проект для одного теста."""
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.clock = [100.0]
        self.control = FakeControl(self.base)
        self.s = Service(
            self.base / "metadata.db",
            self.control,
            clock=lambda: self.clock[0],
            mount_check=lambda _: True,
        )
        self.binding = self.call(
            "project.create",
            project_id="p1",
            owner_id="u1",
            quotas={"live": 2**25, "total": 2**26, "state": 2**25},
        )

    def tearDown(self):
        """Освободить grants, SQLite и временный filesystem tree."""
        self.s.close()
        self.tmp.cleanup()

    def call(self, operation, **data):
        """Выполнить RPC от доверенного Backend test identity."""
        return self.s.request("ocean-backend", operation, data)

    def issue(self, directory="Backend", session=None):
        """Выдать Node grant с синтетическими native session metadata."""
        return self.call(
            "grant.create",
            project_id="p1",
            directory=directory,
            session_id=session or str(uuid.uuid4()),
            node_cn="ocean-node-test",
            native_session_id="native-1",
            agent_type="test",
            harness_version="1",
        )

    def node(self, grant, operation, **data):
        """Выполнить Node RPC с CN и token указанного grant."""
        return self.s.request(
            "ocean-node-test",
            operation,
            {"grant_id": grant["grant_id"], **data},
            grant["token"],
        )

    def assert_code(self, code, fn):
        """Проверить, что отказ имеет ожидаемый storage error code."""
        with self.assertRaises(StorageError) as error:
            fn()
        self.assertEqual(code, error.exception.code)

    def test_create_idempotency_and_owner_conflict(self):
        count = len(self.control.calls)
        self.call(
            "project.create",
            project_id="p1",
            owner_id="u1",
            quotas={"live": 2**25, "total": 2**26, "state": 2**25},
        )
        self.assertEqual(count, len(self.control.calls))
        self.assert_code(
            "Conflict",
            lambda: self.call(
                "project.create",
                project_id="p1",
                owner_id="u2",
                quotas={"live": 2**25, "total": 2**26, "state": 2**25},
            ),
        )

    def test_bad_quota_does_not_reserve_project_id(self):
        self.assert_code(
            "InvalidQuota",
            lambda: self.call(
                "project.create", project_id="bad", owner_id="u1", quotas={}
            ),
        )
        self.assertIsNone(
            self.s.db.execute(
                "SELECT id FROM projects WHERE id='bad'"
            ).fetchone()
        )

    def test_cas_preserves_latest_content(self):
        first = self.call(
            "file.write",
            project_id="p1",
            path="Backend/a",
            content=encoded(b"one"),
            expected_revision=None,
        )
        self.assert_code(
            "RevisionConflict",
            lambda: self.call(
                "file.write",
                project_id="p1",
                path="Backend/a",
                content=encoded(b"two"),
                expected_revision=None,
            ),
        )
        self.call(
            "file.write",
            project_id="p1",
            path="Backend/a",
            content=encoded(b"two"),
            expected_revision=first["revision"],
        )
        self.assertEqual(
            encoded(b"two"),
            self.call("file.read", project_id="p1", path="Backend/a")[
                "content"
            ],
        )

    def test_grant_scope_and_identity(self):
        self.call(
            "file.write",
            project_id="p1",
            path="Frontend/secret",
            content=encoded(b"secret"),
            expected_revision=None,
        )
        g = self.issue()
        for path in (
            "../Frontend/secret",
            "/Frontend/secret",
            "a/../../secret",
            ".zfs/snapshot/x",
        ):
            self.assert_code(
                "InvalidPath",
                lambda path=path: self.node(g, "workspace.read", path=path),
            )
        self.assert_code(
            "Forbidden",
            lambda: self.s.request(
                "ocean-node-other",
                "workspace.list",
                {"grant_id": g["grant_id"]},
                g["token"],
            ),
        )
        self.assert_code(
            "Forbidden",
            lambda: self.s.request(
                "ocean-node-test", "project.get", {"project_id": "p1"}
            ),
        )
        self.assert_code(
            "Forbidden",
            lambda: self.s.request(
                "ocean-node-test",
                "workspace.list",
                {"grant_id": g["grant_id"]},
                "wrong",
            ),
        )

    def test_symlink_and_hardlink_rejected(self):
        root = Path(self.binding["project"]["path"])
        (root / "Frontend" / "secret").write_bytes(b"secret")
        (root / "Backend" / "link").symlink_to(root / "Frontend" / "secret")
        os.link(root / "Frontend" / "secret", root / "Backend" / "hard")
        g = self.issue()
        with self.assertRaises(OSError):
            self.node(g, "workspace.read", path="link")
        self.assert_code(
            "BoundaryViolation",
            lambda: self.node(g, "workspace.read", path="hard"),
        )

    def test_directory_lock_parent_child_and_sibling(self):
        self.call("file.mkdir", project_id="p1", path="Backend/API")
        self.issue("Backend/API")
        for path in ("", "Backend", "Backend/API"):
            self.assert_code(
                "LockConflict", lambda path=path: self.issue(path)
            )
        self.issue("Frontend")

    def test_phase_fencing(self):
        g = self.issue()
        self.assert_code(
            "WriterPhase",
            lambda: self.node(
                g,
                "workspace.write",
                path="a",
                content=encoded(b"a"),
                expected_revision=None,
            ),
        )
        self.call("grant.phase", grant_id=g["grant_id"], phase="agent")
        self.node(
            g,
            "workspace.write",
            path="a",
            content=encoded(b"a"),
            expected_revision=None,
        )
        self.assert_code(
            "LockConflict",
            lambda: self.call(
                "file.write",
                project_id="p1",
                path="Backend/b",
                content=encoded(b"b"),
                expected_revision=None,
            ),
        )
        self.call("grant.revoke", grant_id=g["grant_id"])
        self.assert_code("StaleGrant", lambda: self.node(g, "workspace.list"))
        self.call(
            "file.write",
            project_id="p1",
            path="Backend/b",
            content=encoded(b"b"),
            expected_revision=None,
        )

    def test_locked_directory_cannot_be_replaced(self):
        self.issue()
        self.assert_code(
            "LockConflict",
            lambda: self.call(
                "file.rename", project_id="p1", path="Backend", target="Other"
            ),
        )

    def test_expired_grant_is_not_renewable(self):
        g = self.issue()
        self.clock[0] += 301
        self.assert_code("StaleGrant", lambda: self.node(g, "workspace.list"))
        self.assert_code(
            "StaleGrant",
            lambda: self.call("grant.renew", grant_id=g["grant_id"]),
        )
        self.issue()

    def test_restart_revokes_grants(self):
        g = self.issue()
        self.s.close()
        self.s = Service(
            self.base / "metadata.db",
            self.control,
            clock=lambda: self.clock[0],
            mount_check=lambda _: True,
        )
        self.assert_code("StaleGrant", lambda: self.node(g, "workspace.list"))

    def test_checkpoint_resume_on_new_grant(self):
        session = str(uuid.uuid4())
        g = self.issue(session=session)
        generation = str(uuid.uuid4())
        payload = dict(
            generation_id=generation,
            expected_generation=None,
            consistency="quiesced",
            files={"nested/history.jsonl": encoded(b'{"message":"hello"}\n')},
        )
        first = self.node(g, "checkpoint.commit", **payload)
        self.assertEqual(first, self.node(g, "checkpoint.commit", **payload))
        self.call("grant.revoke", grant_id=g["grant_id"])
        next_grant = self.issue(session=session)
        self.assertGreater(next_grant["epoch"], g["epoch"])
        state = self.node(next_grant, "checkpoint.restore")
        self.assertEqual(payload["files"], state["files"])
        self.assertEqual(generation, state["generation"])

    def test_checkpoint_validation_and_tamper(self):
        g = self.issue()
        self.assert_code(
            "InvalidPath",
            lambda: self.node(
                g,
                "checkpoint.commit",
                generation_id=str(uuid.uuid4()),
                consistency="quiesced",
                files={"../escape": encoded(b"x")},
            ),
        )
        self.assert_code(
            "InvalidCheckpoint",
            lambda: self.node(
                g,
                "checkpoint.commit",
                generation_id=str(uuid.uuid4()),
                consistency="live",
                files={"db": encoded(b"x")},
            ),
        )
        generation = str(uuid.uuid4())
        self.node(
            g,
            "checkpoint.commit",
            generation_id=generation,
            expected_generation=None,
            consistency="quiesced",
            files={"db": encoded(b"x")},
        )
        path = (
            Path(self.binding["state"]["path"])
            / self.s.grant(g["grant_id"], "ocean-node-test", g["token"])[
                "session"
            ]
            / "generations"
            / generation
            / "native-state/db"
        )
        path.write_bytes(b"corrupt")
        self.assert_code(
            "CorruptState", lambda: self.node(g, "checkpoint.restore")
        )

    def test_snapshot_requires_no_active_writer_and_is_idempotent(self):
        g = self.issue()
        snapshot_id = str(uuid.uuid4())
        self.assert_code(
            "LockConflict",
            lambda: self.call(
                "snapshot.create", project_id="p1", snapshot_id=snapshot_id
            ),
        )
        self.call("grant.revoke", grant_id=g["grant_id"])
        first = self.call(
            "snapshot.create", project_id="p1", snapshot_id=snapshot_id
        )
        self.assertEqual(
            first,
            self.call(
                "snapshot.create", project_id="p1", snapshot_id=snapshot_id
            ),
        )

    def test_config_not_exposed_to_workspace(self):
        g = self.issue("")
        self.assertNotIn(".agents", self.node(g, "workspace.list")["entries"])
        self.assert_code(
            "Forbidden", lambda: self.node(g, "workspace.list", path=".agents")
        )

    def test_file_requires_explicit_revision(self):
        self.assert_code(
            "PreconditionRequired",
            lambda: self.call(
                "file.write", project_id="p1", path="x", content=encoded(b"x")
            ),
        )

    def test_config_projection_is_allowlisted_and_pinned(self):
        revision = self.call(
            "file.write",
            project_id="p1",
            path=".agents/shared/instructions.md",
            content=encoded(b"original instructions"),
            expected_revision=None,
        )["revision"]
        g = self.call(
            "grant.create",
            project_id="p1",
            directory="Backend",
            session_id=str(uuid.uuid4()),
            node_cn="ocean-node-test",
            native_session_id="native",
            agent_type="test",
            harness_version="1",
            config_paths=[".agents/shared/instructions.md"],
        )
        self.call(
            "file.write",
            project_id="p1",
            path=".agents/shared/instructions.md",
            content=encoded(b"new instructions"),
            expected_revision=revision,
        )
        projection = self.node(g, "grant.config")["files"]
        self.assertEqual([".agents/shared/instructions.md"], list(projection))
        self.assertEqual(
            encoded(b"original instructions"),
            projection[".agents/shared/instructions.md"]["content"],
        )

    def test_sibling_prefix_not_confused(self):
        self.call("file.mkdir", project_id="p1", path="Backend2")
        self.issue("Backend")
        self.issue("Backend2")

    def test_special_file_rejected_without_blocking(self):
        root = Path(self.binding["project"]["path"])
        os.mkfifo(root / "Backend/fifo")
        g = self.issue()
        self.assert_code(
            "BoundaryViolation",
            lambda: self.node(g, "workspace.read", path="fifo"),
        )

    def test_second_authority_is_rejected(self):
        with self.assertRaises(RuntimeError):
            Service(self.base / "metadata.db", self.control)

    def test_unmounted_dataset_does_not_fall_back_to_system_disk(self):
        self.s.mount_check = lambda _: False
        self.assert_code(
            "StorageUnavailable",
            lambda: self.call("file.list", project_id="p1"),
        )

    def test_checkpoint_orphan_reconciliation(self):
        g = self.issue()
        generation = str(uuid.uuid4())
        self.s.db.execute(
            (
                "CREATE TRIGGER simulate_crash BEFORE INSERT ON generations\n"
                "                         BEGIN SELECT RAISE(ABORT,'injected "
                "metadata failure'); END"
            )
        )
        payload = dict(
            generation_id=generation,
            expected_generation=None,
            consistency="quiesced",
            files={"history": encoded(b"consistent state")},
        )
        import sqlite3

        with self.assertRaises(sqlite3.IntegrityError):
            self.node(g, "checkpoint.commit", **payload)
        self.assertIsNone(self.node(g, "checkpoint.restore")["generation"])
        self.s.db.execute("DROP TRIGGER simulate_crash")
        self.assertTrue(
            self.node(g, "checkpoint.commit", **payload)["durable"]
        )
        self.assertEqual(
            payload["files"], self.node(g, "checkpoint.restore")["files"]
        )

    def test_soft_delete_and_purge_preconditions(self):
        self.assert_code(
            "Conflict",
            lambda: self.call(
                "project.purge", project_id="p1", confirmation="p1"
            ),
        )
        self.call("project.delete", project_id="p1")
        self.assert_code(
            "NotReady", lambda: self.call("file.list", project_id="p1")
        )
        self.assert_code(
            "ConfirmationRequired",
            lambda: self.call(
                "project.purge", project_id="p1", confirmation="other"
            ),
        )
        self.call("project.undelete", project_id="p1")
        self.call("file.list", project_id="p1")

    def test_rename_overwrite_requires_destination_revision(self):
        for name in ("source", "target"):
            self.call(
                "file.write",
                project_id="p1",
                path=name,
                content=encoded(name.encode()),
                expected_revision=None,
            )
        self.assert_code(
            "RevisionConflict",
            lambda: self.call(
                "file.rename", project_id="p1", path="source", target="target"
            ),
        )
        revision = self.call("file.read", project_id="p1", path="target")[
            "revision"
        ]
        self.call(
            "file.rename",
            project_id="p1",
            path="source",
            target="target",
            expected_target_revision=revision,
        )
        self.assertEqual(
            encoded(b"source"),
            self.call("file.read", project_id="p1", path="target")["content"],
        )

    def test_backup_captures_metadata_and_blocks_active_grants(self):
        backup_id = str(uuid.uuid4())
        g = self.issue()
        self.assert_code(
            "LockConflict",
            lambda: self.call("backup.prepare", backup_id=backup_id),
        )
        self.call("grant.revoke", grant_id=g["grant_id"])
        result = self.call("backup.prepare", backup_id=backup_id)
        self.assertTrue(Path(result["metadata_file"]).exists())
        self.assertEqual(
            result, self.call("backup.prepare", backup_id=backup_id)
        )
        self.assertFalse(result["keys_included"])

    def test_quota_error_does_not_publish_new_revision(self):
        from unittest.mock import patch
        import errno

        self.call(
            "file.write",
            project_id="p1",
            path="x",
            content=encoded(b"old"),
            expected_revision=None,
        )
        revision = self.call("file.read", project_id="p1", path="x")[
            "revision"
        ]
        with patch(
            "ocean_zfs.files.os.fsync",
            side_effect=OSError(errno.ENOSPC, "full"),
        ):
            with self.assertRaises(OSError):
                self.call(
                    "file.write",
                    project_id="p1",
                    path="x",
                    content=encoded(b"new"),
                    expected_revision=revision,
                )
        self.assertEqual(
            encoded(b"old"),
            self.call("file.read", project_id="p1", path="x")["content"],
        )


if __name__ == "__main__":
    unittest.main()
