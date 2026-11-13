"""Process boundary fixture. It uses PostgreSQL for Backend and a fixture file for Storage."""

import json
import os
import sys
from pathlib import Path

from ocean_backend.config import Settings, Timing
from ocean_backend.core import Secrets, connect
from ocean_backend.worker import Execution
from tests.doubles import Services


EXTERNAL_FIELDS = ("grants", "grant_operations", "sessions", "node_operations", "generation")


class CrashServices(Services):
    def __init__(self, point, state_file, method):
        super().__init__()
        self.point = point
        self.state_file = state_file
        self.method = method
        if state_file.exists():
            initial = json.loads(state_file.read_text(encoding="utf-8"))
            for name in EXTERNAL_FIELDS:
                setattr(self, name, initial[name])

    def call(self, service, envelope, path):
        if not envelope or envelope["operation"] != self.method:
            return super().call(service, envelope, path)
        if self.point == "after_effect":
            super().call(service, envelope, path)
            with self.state_file.open("w", encoding="utf-8") as output:
                json.dump({**{name: getattr(self, name) for name in EXTERNAL_FIELDS}, "envelope": envelope}, output)
                output.flush()
                os.fsync(output.fileno())
        os._exit(72)


def main():
    identifier, point, state_path, method = sys.argv[1:]
    dsn = os.environ["OCEAN_TEST_CHILD_DSN"]
    settings = Settings(dsn, Secrets(b"x" * 32), "https://clerk.example", (), None, {}, {}, Timing())
    with connect(dsn) as db:
        row = db.execute("SELECT * FROM operations WHERE id=%s", (identifier,)).fetchone()
        Execution(db, settings, row, CrashServices(point, Path(state_path), method).factory).process()


if __name__ == "__main__":
    main()
