"""One-shot loss or crash injection for an explicitly selected VM fixture."""

import argparse
import os
import signal
import threading
from pathlib import Path
from uuid import UUID

from ocean_backend.config import Settings
from ocean_backend.core import connect
from ocean_backend.rpc import Uncertain, client
from ocean_backend.worker import run

METHODS = ("grant.create", "grant.renew", "session.lease_update", "session.turn", "session.quiesce",
           "session.checkpoint", "session.finish", "grant.revoke")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("method", choices=METHODS)
    parser.add_argument("fault", choices=("ignore_ack", "before_send", "after_effect"))
    parser.add_argument("--fixture-project", required=True, type=UUID)
    parser.add_argument("--fixture-session", type=UUID)
    parser.add_argument("--marker", required=True, type=Path)
    args = parser.parse_args()
    if args.method != "grant.create" and not args.fixture_session:
        parser.error("A fixture session is required for this RPC")
    settings = Settings.load()
    with connect(settings.dsn) as db:
        project = db.execute("SELECT name FROM projects WHERE id=%s", (args.fixture_project,)).fetchone()
        if not project or not project["name"].startswith("backend-vm-"):
            parser.error("Use a newly created backend-vm- fixture project")
        if args.fixture_session and not db.execute("SELECT 1 FROM sessions WHERE id=%s AND project_id=%s",
                                                   (args.fixture_session, args.fixture_project)).fetchone():
            parser.error("The session must belong to the fixture project")

        def factory(config, row, service):
            upstream = client(config, row, service)

            class FaultTransport:
                def call(self, envelope=None, *, path="/v1/rpc"):
                    if not envelope or envelope["operation"] != args.method or args.marker.exists():
                        return upstream.call(envelope, path=path)
                    data = envelope["data"]
                    if args.method == "grant.create":
                        selected = data.get("project_id") == str(args.fixture_project)
                    elif args.method == "grant.revoke":
                        selected = db.execute("SELECT 1 FROM sessions WHERE id=%s AND grant_id=%s",
                                              (args.fixture_session, data["grant_id"])).fetchone() is not None
                    else:
                        selected = (envelope.get("session_id") or data.get("session_id")) == str(args.fixture_session)
                    if not selected:
                        return upstream.call(envelope, path=path)
                    if args.fault != "before_send":
                        upstream.call(envelope, path=path)
                    with args.marker.open("x", encoding="ascii") as marker:
                        marker.write(envelope["operation_id"] + "\n")
                        marker.flush()
                        os.fsync(marker.fileno())
                    if args.fault == "ignore_ack":
                        raise Uncertain()
                    os._exit(72)

            return FaultTransport()

        stop = threading.Event()
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
        signal.signal(signal.SIGINT, lambda *_: stop.set())
        run(db, settings, stop, factory)


if __name__ == "__main__":
    main()
