"""Экспортировать encrypted full-stream backup bundle на Storage Server.

Команда root готовит согласованные snapshots/metadata через API,
затем сохраняет raw ZFS streams и hashes в root-owned export dir.
Ключи не включаются; перенос и внешняя retention выполняются отдельно.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import uuid
from pathlib import Path

from .client import Client
from .files import Tree


def sha256(path):
    """Посчитать SHA-256 потоком без загрузки целого ZFS stream в память."""
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def main():
    """Экспортировать raw streams и отдельно подготовленную metadata."""
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--config", default="/etc/ocean-zfs/clients/backend.json"
    )
    parser.add_argument("--backup-id", default=None)
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error(
            "ZFS stream export requires the Storage Server administrator"
        )
    backup_id = (
        str(uuid.UUID(args.backup_id)) if args.backup_id else str(uuid.uuid4())
    )
    client = Client(**json.loads(Path(args.config).read_text()))
    catalog = client.call("backup.prepare", backup_id=backup_id)
    source = Path("/var/lib/ocean-zfs/backups") / backup_id
    directory = Path("/var/lib/ocean-zfs-exports") / backup_id
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with Tree("/var/lib/ocean-zfs/backups") as root:
        with root.subtree(backup_id) as prepared:
            metadata, _ = prepared.read("metadata.sqlite3")
            prepared_catalog, _ = prepared.read("catalog.json")
    for name, content in (
        ("metadata.sqlite3", metadata),
        ("catalog.json", prepared_catalog),
    ):
        path = directory / name
        with open(path, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
    hashes = {}
    for entry in catalog["projects"]:
        for role, reference in entry["snapshots"].items():
            if role not in ("project", "state") or not re.fullmatch(
                (
                    "[A-Za-z][A-Za-z0-9_-]*/ocean/users/[a-z0-9-]+/(projects|s"
                    "ession-state)/[a-z0-9-]+@ocean-[a-f0-9]{32}"
                ),
                reference,
            ):
                raise ValueError("Invalid managed snapshot reference")
            path = directory / (entry["project_id"] + "-" + role + ".zfs")
            if not path.exists():
                temporary = path.with_suffix(".part")
                with open(temporary, "wb") as stream:
                    subprocess.run(
                        ["/usr/sbin/zfs", "send", "-w", reference],
                        stdout=stream,
                        check=True,
                    )
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, path)
            hashes[path.name] = sha256(path)
    hashes["metadata.sqlite3"] = sha256(directory / "metadata.sqlite3")
    hashes["catalog.json"] = sha256(directory / "catalog.json")
    manifest = directory / "SHA256SUMS"
    with open(manifest, "w") as stream:
        for name, digest in sorted(hashes.items()):
            stream.write(f"{digest}  {name}\n")
        stream.flush()
        os.fsync(stream.fileno())
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    print(
        json.dumps(
            {
                "backup_id": backup_id,
                "bundle": str(directory),
                "files": hashes,
                "external_copy": False,
                "keys_included": False,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
