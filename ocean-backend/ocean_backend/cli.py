import argparse
import json
import signal
import threading
from pathlib import Path

from .commands import configure_registry
from .config import Settings
from .core import connect, identity


def main():
    parser = argparse.ArgumentParser(prog="python -m ocean_backend.cli")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("worker")
    commands.add_parser("admin").add_argument("subject")
    commands.add_parser("registry").add_argument("specification", type=Path)
    args = parser.parse_args()
    try:
        settings = Settings.load()
        with connect(settings.dsn) as db:
            if args.command == "admin":
                if not args.subject.startswith("user_") or len(args.subject) > 255:
                    raise ValueError()
                with db.transaction():
                    identity(db, settings.issuer, args.subject, admin=True)
            elif args.command == "registry":
                configure_registry(db, settings, json.loads(args.specification.read_text(encoding="utf-8")))
            else:
                from .worker import run

                stop = threading.Event()
                signal.signal(signal.SIGINT, lambda *_: stop.set())
                signal.signal(signal.SIGTERM, lambda *_: stop.set())
                run(db, settings, stop)
    except Exception:
        parser.exit(1, "Ocean command failed. Check configuration, schema and service diagnostics.\n")


if __name__ == "__main__":
    main()
