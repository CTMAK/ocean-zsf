"""Создавать idle-project snapshots и удалять только свою старую историю.

Active grants приводят к пропуску проекта. Clones и holds могут
блокировать retention; гарантированный RPO этим timer не задаётся.
"""

import argparse
import json
import logging
import os
import uuid
from pathlib import Path

from .client import Client
from .errors import StorageError


def main():
    """Создать снимки Ready проектов и сохранить bounded retention state."""
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--config", default="/etc/ocean-zfs/clients/backend.json"
    )
    parser.add_argument(
        "--state", default="/var/lib/ocean-zfs-admin/scheduler.json"
    )
    parser.add_argument("--retain", type=int, default=96)
    args = parser.parse_args()
    if args.retain < 1:
        parser.error("retain must be positive")
    logging.basicConfig(level=logging.INFO)
    client = Client(**json.loads(Path(args.config).read_text()))
    state_path = Path(args.state)
    state_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    for project in client.call("project.list")["projects"]:
        if project["status"] != "ready":
            continue
        project_id = project["id"]
        snapshot = str(uuid.uuid4())
        try:
            client.call(
                "snapshot.create", project_id=project_id, snapshot_id=snapshot
            )
        except StorageError as error:
            if error.code == "LockConflict":
                logging.info(
                    (
                        "Skip active project %s; no snapshot RPO guarantee "
                        "while active"
                    ),
                    project_id,
                )
                continue
            raise
        history = state.setdefault(project_id, [])
        history.append(snapshot)
        while len(history) > args.retain:
            old = history[0]
            try:
                client.call(
                    "snapshot.delete",
                    project_id=project_id,
                    snapshot_id=old,
                    confirmation=old,
                )
            except StorageError:
                logging.exception(
                    "Retention blocked (clone/hold or control failure) for %s",
                    project_id,
                )
                break
            history.pop(0)
        logging.info(
            "Snapshot created for %s; managed retained count %s",
            project_id,
            len(history),
        )
    temporary = state_path.with_suffix(".json.tmp")
    with open(temporary, "w") as stream:
        json.dump(state, stream, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    os.chmod(temporary, 0o600)
    os.replace(temporary, state_path)


if __name__ == "__main__":
    main()
