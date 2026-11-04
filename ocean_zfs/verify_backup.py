"""Проверять raw receive project/state пары из backup smoke fixture.

Нужны отдельно сохранённые encryption keys. Live binding не меняется.
В finally удаляется только созданный этим запуском verify namespace,
в том числе при ошибке проверки.
"""

import argparse
import hashlib
import json
import os
import sqlite3
import subprocess
import uuid
from contextlib import closing
from pathlib import Path

from .backup import sha256
from .executor import identifier
from .files import Tree


def run(*args):
    """Выполнить операторскую zfs-команду без shell и вернуть stdout."""
    return subprocess.run(
        ["/usr/sbin/zfs", *args], capture_output=True, text=True, check=True
    ).stdout.strip()


def main():
    """Проверить bundle, восстановить fixture и удалить временные datasets."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--bundle", required=True)
    parser.add_argument("--dataset-root", default="oceanpool/ocean")
    parser.add_argument("--project", required=True)
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("Run as Storage Server administrator")
    project = identifier(args.project)
    bundle = Path(args.bundle)
    for line in (bundle / "SHA256SUMS").read_text().splitlines():
        digest, name = line.split("  ", 1)
        if (
            Path(name).name != name
            or (bundle / name).is_symlink()
            or sha256(bundle / name) != digest
        ):
            raise ValueError("Backup checksum/path verification failed")
    catalog = json.loads((bundle / "catalog.json").read_text())
    if not any(p["project_id"] == project for p in catalog["projects"]):
        raise ValueError("Project is absent from backup catalog")
    prefix = args.dataset_root + "/service/verify-" + uuid.uuid4().hex
    # dataset-root задаёт оператор, а не удалённый API-клиент.
    run("create", "-o", "canmount=off", "-o", "mountpoint=none", prefix)
    mounts = {}
    try:
        for role in ("project", "state"):
            dataset = prefix + "/" + role
            with open(bundle / f"{project}-{role}.zfs", "rb") as stream:
                subprocess.run(
                    [
                        "/usr/sbin/zfs",
                        "receive",
                        "-u",
                        "-o",
                        "canmount=off",
                        "-o",
                        "mountpoint=none",
                        dataset,
                    ],
                    stdin=stream,
                    check=True,
                )
            key = Path("/etc/ocean-zfs/keys") / f"{project}-{role}.key"
            run("load-key", "-L", "file://" + str(key), dataset)
            mount = Path("/srv/ocean/recovery") / (
                prefix.rsplit("/", 1)[1] + "-" + role
            )
            run(
                "set",
                "readonly=on",
                "canmount=on",
                f"mountpoint={mount}",
                dataset,
            )
            if run("get", "-H", "-o", "value", "mounted", dataset) != "yes":
                run("mount", dataset)
            mounts[role] = mount
        with closing(
            sqlite3.connect(
                "file:" + str(bundle / "metadata.sqlite3") + "?mode=ro",
                uri=True,
            )
        ) as metadata:
            if (
                metadata.execute("PRAGMA integrity_check").fetchone()[0]
                != "ok"
            ):
                raise ValueError("Restored metadata integrity check failed")
            sessions = metadata.execute(
                (
                    "SELECT id,generation FROM sessions WHERE project=? AND "
                    "generation IS NOT NULL"
                ),
                (project,),
            ).fetchall()
        verified = 0
        for session, generation in sessions:
            identifier(session)
            identifier(generation)
            root = mounts["state"] / session / "generations" / generation
            with Tree(root) as tree:
                manifest = json.loads(tree.read("manifest.json")[0])
                for name, digest in manifest["files"].items():
                    content, actual = tree.read("native-state/" + name)
                    if actual != digest:
                        raise ValueError("Restored session checksum mismatch")
                    if name.endswith(".db"):
                        database = sqlite3.connect(
                            "file:"
                            + str(root / "native-state" / name)
                            + "?mode=ro&immutable=1",
                            uri=True,
                        )
                        try:
                            if (
                                database.execute(
                                    "PRAGMA integrity_check"
                                ).fetchone()[0]
                                != "ok"
                            ):
                                raise ValueError(
                                    "Restored SQLite integrity check failed"
                                )
                        finally:
                            database.close()
                    verified += 1
        with Tree(mounts["project"]) as files:
            result, _ = files.read("Backend/API/result.txt")
            if result != b"Ocean remote execution OK\n":
                raise ValueError(
                    "Restored project contents do not match smoke fixture"
                )
        print(
            json.dumps(
                {
                    "project_id": project,
                    "verified_native_files": verified,
                    "raw_receive": True,
                    "metadata_integrity": True,
                    "live_binding_changed": False,
                }
            )
        )
    finally:
        # Удаляется только namespace текущего verify run, не live data.
        run("destroy", "-r", prefix)


if __name__ == "__main__":
    main()
