from uuid import uuid4

from .core import AUTHORITY_LOCK, Problem, overlaps

FILES = ("file.write", "file.mkdir", "file.rename", "file.remove")


def owned_project(db, actor, project_id, *, lock=False):
    query = "SELECT * FROM projects WHERE id=%s AND owner_id=%s"
    row = db.execute(query + (" FOR UPDATE" if lock else ""), (project_id, actor)).fetchone()
    if not row:
        raise Problem("NotFound", 404)
    return row


def owned_session(db, actor, session_id):
    row = db.execute("""SELECT s.* FROM sessions s JOIN projects p ON p.id=s.project_id
                         WHERE s.id=%s AND p.owner_id=%s""", (session_id, actor)).fetchone()
    if not row:
        raise Problem("NotFound", 404)
    return row


def authority_ready(db, timing):
    return db.execute("""SELECT 1 FROM authority_status a JOIN pg_locks l ON l.pid=a.backend_pid
        WHERE a.ready AND a.observed_at > clock_timestamp() - %s * interval '1 second'
        AND l.locktype='advisory' AND l.granted AND l.objsubid=1 AND l.mode='ExclusiveLock'
        AND l.database=(SELECT oid FROM pg_database WHERE datname=current_database())
        AND l.classid=%s::oid AND l.objid=%s::oid""",
        (timing.observation_max_age, AUTHORITY_LOCK >> 32, AUTHORITY_LOCK & 0xFFFFFFFF)).fetchone() is not None


def choose_worker(db, storage_id, existing, timing):
    workers = db.execute("""SELECT w.* FROM workers w JOIN worker_storages ws ON ws.worker_id=w.id
        WHERE ws.storage_id=%s AND w.enabled AND w.ready
        AND w.observed_at > clock_timestamp() - %s * interval '1 second'
        AND (%s::text IS NULL OR w.id=%s) ORDER BY w.id FOR UPDATE OF w""",
        (storage_id, timing.observation_max_age, existing, existing)).fetchall()
    for worker in workers:
        reserved = {row["slot"] for row in db.execute(
            "SELECT slot FROM reservations WHERE worker_id=%s", (worker["id"],))}
        slots = min(worker["slots"], worker["capabilities"]["capacity"]["max_sessions"])
        slot = next((index for index in range(1, slots + 1) if index not in reserved), None)
        if slot is not None:
            return worker["id"], slot
    raise Problem("NoWorkerCapacity")


def insert_operation(db, secrets, actor, idem_scope, idem_key, kind, inputs, *,
                     project=None, session=None, scope=None, target=None, trace=None, fingerprint=None):
    operation = uuid4()
    db.execute("""INSERT INTO operations
        (id, actor_id, idem_scope, idem_key, fingerprint, trace_id, kind, project_id, session_id,
         scope, target, input_secret) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (operation, actor, idem_scope, idem_key, fingerprint or secrets.fingerprint(inputs),
         trace or uuid4(), kind, project, session, scope, target, secrets.encrypt(operation, inputs)))
    return operation


def submit(db, settings, actor, key, kind, inputs, *, trace, project_id=None, session_id=None):
    domain = f"session/{session_id}" if session_id else f"project/{project_id}" if project_id else "projects"
    fingerprint = settings.secrets.fingerprint({"kind": kind, "input": inputs})
    with db.transaction():
        db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                   (f"{actor}/{domain}/{key}",))
        previous = db.execute("""SELECT id, fingerprint FROM operations
            WHERE actor_id=%s AND idem_scope=%s AND idem_key=%s""", (actor, domain, key)).fetchone()
        if previous:
            if previous["fingerprint"] != fingerprint:
                raise Problem("IdempotencyConflict")
            return previous["id"]
        if not authority_ready(db, settings.timing):
            raise Problem("OrchestrationUnavailable", 503)
        session = owned_session(db, actor, session_id) if session_id else None
        if session:
            project_id = session["project_id"]
        scope = inputs.get("path")
        target = inputs.get("target")
        reservation = None
        if kind == "project.create":
            project_id = uuid4()
            storage = db.execute("""SELECT id FROM storages WHERE enabled AND ready AND
                observed_at > clock_timestamp() - %s * interval '1 second' ORDER BY id LIMIT 1""",
                (settings.timing.observation_max_age,)).fetchone()
            if not storage:
                raise Problem("StorageUnavailable", 503)
            policy = inputs["quota_policy"]
            if policy not in settings.quotas:
                raise Problem("InvalidQuotaPolicy", 422)
            db.execute("INSERT INTO projects VALUES (%s,%s,%s,%s,%s,'Provisioning',NULL)",
                       (project_id, actor, storage["id"], inputs["name"], policy))
            inputs = {"project_id": str(project_id), "owner_id": str(actor),
                      "quotas": settings.quotas[policy]}
        else:
            project = owned_project(db, actor, project_id, lock=True)
            if project["status"] != "Ready":
                raise Problem("ProjectNotReady")
            if session:
                session = owned_session(db, actor, session_id)
                scope = session["scope"]
            if kind in {"session.launch", "session.resume"}:
                if session and (session["status"] != "Finished" or not session["generation"]):
                    raise Problem("InvalidSessionState")
                locks = db.execute("SELECT scope FROM directory_locks WHERE project_id=%s", (project_id,))
                if any(overlaps(scope, row["scope"]) for row in locks):
                    raise Problem("DirectoryLocked")
                pending = db.execute("""SELECT scope, target FROM operations WHERE project_id=%s
                    AND kind=ANY(%s) AND status='RecoveryRequired'""", (project_id, list(FILES)))
                if any(overlaps(scope, row["scope"]) or row["target"] is not None
                       and overlaps(scope, row["target"]) for row in pending):
                    raise Problem("FileOutcomeUnknown")
                if not db.execute("""SELECT 1 FROM storages WHERE id=%s AND enabled AND ready
                    AND observed_at > clock_timestamp() - %s * interval '1 second' FOR SHARE""",
                    (project["storage_id"], settings.timing.observation_max_age)).fetchone():
                    raise Problem("StorageUnavailable", 503)
                reservation = choose_worker(db, project["storage_id"],
                                            session["worker_id"] if session else None, settings.timing)
                if session:
                    inputs = {**inputs, "previous_epoch": session["epoch"]}
                    db.execute("""UPDATE sessions SET status='Launching', reason=NULL, phase='browser',
                        grant_id=NULL, epoch=NULL, grant_secret=NULL, deadline=NULL, writers_stopped=false,
                        checkpoint_confirmed=false, cleanup_confirmed=false, fenced=false,
                        revision=revision+1 WHERE id=%s""", (session_id,))
                else:
                    session_id = uuid4()
                    db.execute("""INSERT INTO sessions (id,project_id,worker_id,scope,native_id,status)
                        VALUES (%s,%s,%s,%s,%s,'Launching')""",
                        (session_id, project_id, reservation[0], scope, str(session_id)))
                db.execute("INSERT INTO directory_locks (session_id,project_id,scope) VALUES (%s,%s,%s)",
                           (session_id, project_id, scope))
            elif kind in {"session.turn", "session.save"}:
                retry_save = (kind == "session.save" and session["status"] == "RecoveryRequired"
                              and session["reason"] == "SaveFailed" and session["writers_stopped"])
                if session["status"] != "Running" and not retry_save:
                    raise Problem("InvalidSessionState")
                if db.execute("""SELECT 1 FROM operations WHERE session_id=%s AND kind='session.renew'
                    AND status IN ('Queued','Running')""", (session_id,)).fetchone():
                    raise Problem("SessionBusy")
                if db.execute("""SELECT 1 FROM operations WHERE session_id=%s
                    AND status IN ('Queued','Running') AND kind IN ('session.turn','session.save')""",
                    (session_id,)).fetchone():
                    raise Problem("SessionBusy")
                if kind == "session.save":
                    db.execute("UPDATE sessions SET status='Saving', revision=revision+1 WHERE id=%s",
                               (session_id,))
                elif session["phase"] == "browser":
                    db.execute("UPDATE sessions SET phase='closing', revision=revision+1 WHERE id=%s",
                               (session_id,))
            elif kind in FILES:
                locks = db.execute("""SELECT l.scope,s.phase,s.status FROM directory_locks l
                    JOIN sessions s ON s.id=l.session_id WHERE l.project_id=%s""", (project_id,))
                if any((overlaps(scope, row["scope"]) or target is not None and overlaps(target, row["scope"]))
                       and (kind != "file.write" or row["phase"] != "browser" or row["status"] != "Running")
                       for row in locks):
                    raise Problem("DirectoryLocked")
                pending = db.execute("""SELECT scope,target FROM operations WHERE project_id=%s
                    AND kind=ANY(%s) AND status='RecoveryRequired'""", (project_id, list(FILES)))
                if any(overlaps(new, old) for row in pending for old in (row["scope"], row["target"])
                       for new in (scope, target) if old is not None and new is not None):
                    raise Problem("FileOutcomeUnknown")
                inputs = {"project_id": str(project_id), **inputs}
        operation = insert_operation(db, settings.secrets, actor, domain, key, kind, inputs,
                                     project=project_id, session=session_id, scope=scope, target=target,
                                     trace=trace, fingerprint=fingerprint)
        if reservation:
            db.execute("""INSERT INTO reservations (session_id,worker_id,slot,operation_id)
                VALUES (%s,%s,%s,%s)""", (session_id, *reservation, operation))
        return operation


def configure_registry(db, settings, specification):
    from urllib.parse import urlsplit

    from .config import endpoint

    with db.transaction():
        for storage in specification["storages"]:
            url = endpoint(storage["endpoint"])
            tls = storage["tls_ref"]
            if tls not in settings.tls:
                raise ValueError("Unknown Storage TLS reference")
            result = db.execute("""INSERT INTO storages (id,endpoint,tls_ref,enabled)
                VALUES (%s,%s,%s,%s) ON CONFLICT (id) DO UPDATE SET enabled=excluded.enabled, ready=false
                WHERE storages.endpoint=excluded.endpoint AND storages.tls_ref=excluded.tls_ref""",
                (storage["id"], url, tls, storage["enabled"]))
            if not result.rowcount:
                raise ValueError("Storage endpoint and TLS binding are immutable")
        for worker in specification["workers"]:
            url = endpoint(worker["endpoint"])
            tls = worker["tls_ref"]
            storage_certs = {settings.tls[row["tls_ref"]]["cert"] for row in db.execute(
                "SELECT tls_ref FROM storages WHERE id=ANY(%s)", (worker["storages"],))}
            if (urlsplit(url).port == 9444 or tls not in settings.tls
                    or settings.tls[tls]["cert"] in storage_certs or not worker["storages"]
                    or not 1 <= worker["slots"] <= 100):
                raise ValueError("Invalid worker endpoint, capacity or TLS role")
            result = db.execute("""INSERT INTO workers (id,node_id,endpoint,tls_ref,slots,enabled)
                VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (id) DO UPDATE SET
                enabled=excluded.enabled, slots=excluded.slots, ready=false WHERE workers.endpoint=excluded.endpoint
                AND workers.node_id=excluded.node_id AND workers.tls_ref=excluded.tls_ref""",
                (worker["id"], worker["node_id"], url, tls, worker["slots"], worker["enabled"]))
            if not result.rowcount:
                raise ValueError("Worker endpoint and identity are immutable")
            db.execute("DELETE FROM worker_storages WHERE worker_id=%s", (worker["id"],))
            for storage in worker["storages"]:
                db.execute("INSERT INTO worker_storages VALUES (%s,%s)", (worker["id"], storage))
