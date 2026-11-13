import time
from uuid import uuid4

from psycopg.types.json import Jsonb

from .core import checksum
from .rpc import Rejected, Uncertain, node_envelope, storage_envelope
from .worker import event


def finding(db, kind, resource, code):
    change = db.execute("""INSERT INTO diagnostics (kind,resource,code) VALUES (%s,%s,%s)
        ON CONFLICT (kind,resource) DO UPDATE SET code=excluded.code,observed_at=clock_timestamp()
        WHERE diagnostics.code<>excluded.code""", (kind, str(resource), code))
    if change.rowcount:
        event("reconciliation.finding", code=code)


def reference(value):
    return checksum(str(value).encode("utf-8", errors="backslashreplace"))[:24]


def storage_read(transport, method, data=None):
    return transport.call(storage_envelope(method, data or {}, uuid4(), uuid4()))


def storage_observation(db, settings, factory):
    online = {}
    for storage in db.execute("SELECT * FROM storages ORDER BY id").fetchall():
        storage_id = storage["id"]
        try:
            transport = factory(settings, storage, "storage")
            if storage_read(transport, "ready").get("status") != "ready":
                raise Uncertain()
            projects = storage_read(transport, "project.list").get("projects")
            if not isinstance(projects, list):
                raise Uncertain()
        except (Uncertain, Rejected):
            db.execute("UPDATE storages SET ready=false,observed_at=clock_timestamp() WHERE id=%s", (storage_id,))
            finding(db, "storage", storage_id, "StorageUnavailable")
            continue
        online[storage_id] = transport
        db.execute("UPDATE storages SET ready=true,observed_at=clock_timestamp() WHERE id=%s", (storage_id,))
        db.execute("DELETE FROM diagnostics WHERE kind='storage' AND resource=%s", (storage_id,))
        expected = {str(row["id"]): row for row in db.execute(
            "SELECT id,owner_id,status FROM projects WHERE storage_id=%s", (storage_id,))}
        seen = set()
        for project in projects:
            if not isinstance(project, dict) or not isinstance(project.get("id"), str):
                continue
            project_id = project["id"]
            seen.add(project_id)
            if project_id not in expected:
                finding(db, "storage_project", f"{storage_id}/{reference(project_id)}", "UnmanagedProject")
            elif project.get("owner") != str(expected[project_id]["owner_id"]):
                finding(db, "project", project_id, "StorageOwnerMismatch")
                db.execute("UPDATE projects SET status='RecoveryRequired' WHERE id=%s AND status='Ready'", (project_id,))
        for project_id, project in expected.items():
            if project["status"] == "Ready" and project_id not in seen:
                finding(db, "project", project_id, "StorageProjectMissing")
                db.execute("UPDATE projects SET status='RecoveryRequired' WHERE id=%s AND status='Ready'", (project_id,))
    return online


def worker_observation(db, settings, factory):
    online = {}
    for worker in db.execute("SELECT * FROM workers ORDER BY id").fetchall():
        worker_id = worker["id"]
        try:
            transport = factory(settings, worker, "node")
            inventory = transport.call(path="/v1/inventory")
            capabilities = inventory.get("capabilities")
            sessions = inventory.get("sessions")
            if not isinstance(capabilities, dict) or not isinstance(sessions, list):
                raise Uncertain()
        except (Uncertain, Rejected):
            db.execute("UPDATE workers SET ready=false,observed_at=clock_timestamp() WHERE id=%s", (worker_id,))
            finding(db, "worker", worker_id, "NodeUnavailable")
            continue
        configured_endpoints = {row["endpoint"] for row in db.execute("""SELECT s.endpoint FROM storages s
            JOIN worker_storages ws ON ws.storage_id=s.id WHERE ws.worker_id=%s""", (worker_id,))}
        capacity = capabilities.get("capacity")
        compatible = (inventory.get("node_id") == worker["node_id"] and inventory.get("reconciled") is True
                      and inventory.get("accepting") is True and inventory.get("orphan_count") == 0
                      and capabilities.get("engine") == "docker" and capabilities.get("lease_update") is True
                      and capabilities.get("storage_protocol") == "ocean-zfs-rpc-v1"
                      and capabilities.get("storage_identity") == worker["node_id"]
                      and configured_endpoints == {capabilities.get("storage_endpoint")}
                      and {"agent": "ocean-test", "version": "test-v1"} in (capabilities.get("harnesses") or [])
                      and isinstance(capacity, dict) and type(capacity.get("max_sessions")) is int
                      and 1 <= capacity["max_sessions"] <= 100)
        expected = {str(row["id"]): row for row in db.execute(
            "SELECT id,epoch,grant_id,status FROM sessions WHERE worker_id=%s", (worker_id,))}
        seen = {}
        unknown_active = False
        for item in sessions:
            if not isinstance(item, dict) or not isinstance(item.get("session_id"), str):
                unknown_active = True
                continue
            session_id = item["session_id"]
            seen[session_id] = item
            if session_id not in expected:
                finding(db, "node_session", f"{worker_id}/{reference(session_id)}", "UnmanagedSession")
                if item.get("state") not in {"Finished", "RecoveryRequired"}:
                    unknown_active = True
        ready = bool(compatible and not unknown_active)
        safe_capabilities = {"capacity": {"max_sessions": capacity["max_sessions"]}} if compatible else {}
        db.execute("UPDATE workers SET ready=%s,capabilities=%s,observed_at=clock_timestamp() WHERE id=%s",
                   (ready, Jsonb(safe_capabilities), worker_id))
        if not ready:
            finding(db, "worker", worker_id, "UnknownActiveSession" if unknown_active else "IncompatibleNode")
        else:
            db.execute("DELETE FROM diagnostics WHERE kind='worker' AND resource=%s", (worker_id,))
        if compatible:
            online[worker_id] = (transport, worker, seen)
    return online


def recover_session(db, session, code):
    with db.transaction():
        db.execute("SELECT id FROM projects WHERE id=%s FOR UPDATE", (session["project_id"],))
        result = db.execute("""UPDATE sessions SET status='RecoveryRequired',reason=%s,phase='closed',
            observed_at=clock_timestamp(),revision=revision+1 WHERE id=%s AND revision=%s AND status='Running'""",
            (code, session["id"], session["revision"]))
        if result.rowcount:
            db.execute("UPDATE reservations SET state='Recovery' WHERE session_id=%s", (session["id"],))
            db.execute("UPDATE directory_locks SET state='Recovery' WHERE session_id=%s", (session["id"],))
            finding(db, "session", session["id"], code)


def reconcile(db, settings, factory):
    storages = storage_observation(db, settings, factory)
    workers = worker_observation(db, settings, factory)
    sessions = db.execute("""SELECT s.*,p.storage_id FROM sessions s JOIN projects p ON p.id=s.project_id
        WHERE s.status IN ('Running','RecoveryRequired') AND NOT EXISTS (SELECT 1 FROM operations o WHERE o.session_id=s.id
        AND o.status IN ('Queued','Running')) ORDER BY s.id""").fetchall()
    for session in sessions:
        session_id = session["id"]
        if session["status"] == "RecoveryRequired":
            observe_recovery(db, workers, session)
            continue
        if time.time() >= session["deadline"]:
            recover_session(db, session, "LeaseExpired")
            continue
        if session["worker_id"] not in workers or session["storage_id"] not in storages:
            finding(db, "session", session_id, "ObservationUnavailable")
            continue
        node, worker, inventory = workers[session["worker_id"]]
        if str(session_id) not in inventory:
            recover_session(db, session, "NodeBindingUnconfirmed")
            continue
        step = db.execute("""SELECT r.id FROM rpc_steps r JOIN operations o ON o.id=r.operation_id
            WHERE o.session_id=%s AND r.name='grant' AND o.status='Succeeded'
            ORDER BY o.created_at DESC LIMIT 1""", (session_id,)).fetchone()
        try:
            grant = storage_read(storages[session["storage_id"]], "grant.result", {"operation_id": str(step["id"])})
            status = node.call(node_envelope(worker, session, "session.status", {}, uuid4(), uuid4()))
        except Uncertain:
            finding(db, "session", session_id, "ObservationUnavailable")
            continue
        except Rejected as error:
            if error.code in {"GrantUnavailable", "StaleGrant", "SessionNotFound", "EpochConflict"}:
                recover_session(db, session, "BindingUnconfirmed")
            else:
                finding(db, "session", session_id, "ObservationUnavailable")
            continue
        if (grant.get("epoch") != session["epoch"] or grant.get("grant_id") != session["grant_id"]
                or status.get("state") != "Running" or status.get("epoch") != session["epoch"]
                or status.get("grant_id") != session["grant_id"] or status.get("session_id") != str(session_id)):
            recover_session(db, session, "BindingUnconfirmed")
            continue
        db.execute("UPDATE sessions SET observed_at=clock_timestamp() WHERE id=%s AND revision=%s",
                   (session_id, session["revision"]))
        db.execute("DELETE FROM diagnostics WHERE kind='session' AND resource=%s", (str(session_id),))


def observe_recovery(db, workers, session):
    if not session["grant_id"] or session["worker_id"] not in workers:
        return
    transport, worker, inventory = workers[session["worker_id"]]
    session_id = session["id"]
    if str(session_id) not in inventory:
        finding(db, "session", session_id, "NodeBindingUnconfirmed")
        return
    try:
        observed = transport.call(node_envelope(worker, session, "session.status", {}, uuid4(), uuid4()))
    except (Rejected, Uncertain):
        finding(db, "session", session_id, "ObservationUnavailable")
        return
    if (observed.get("session_id") == str(session_id) and observed.get("epoch") == session["epoch"]
            and observed.get("grant_id") == session["grant_id"]):
        db.execute("""UPDATE sessions SET observed_at=clock_timestamp(),
            writers_stopped=(writers_stopped OR %s) WHERE id=%s AND revision=%s""",
            (observed.get("writers_stopped") is True, session_id, session["revision"]))
