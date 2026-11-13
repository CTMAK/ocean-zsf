import json
import logging
import re
import time
from datetime import UTC, datetime
from uuid import uuid4

from psycopg.types.json import Jsonb

from .commands import FILES, insert_operation
from .core import AUTHORITY_LOCK, overlaps
from .rpc import Rejected, Uncertain, client, node_envelope, storage_envelope

LOG = logging.getLogger("ocean-backend.worker")
SAFE_REJECTIONS = {
    "AlreadyExists", "Conflict", "Forbidden", "GrantExpired", "GrantUnavailable", "InvalidGrant",
    "InvalidPath", "InvalidQuota", "InvalidScope", "InvalidSession", "InvalidState", "LockConflict",
    "NotDirectory", "NotFound", "NotFile", "OutcomeUnknown", "OperationConflict", "OperationFailed",
    "PreconditionRequired", "QuotaExceeded", "RevisionConflict", "SessionNotFound", "StaleGrant",
    "TooLarge", "WriterPhase", "EpochConflict", "ReconciliationRequired", "CapacityExceeded",
}
KNOWN_FILE_FAILURES = {"AlreadyExists", "Forbidden", "InvalidPath", "LockConflict", "NotDirectory",
                       "NotFound", "NotFile", "PreconditionRequired", "RevisionConflict", "TooLarge", "WriterPhase"}


class Pause(Exception):
    pass


class Recovery(Exception):
    def __init__(self, code="OutcomeUnknown", *, known=False):
        self.code = code
        self.known = known


def event(name, *, op=None, step=None, method=None, duration=None, code=None, result=None, known=None, session=None):
    payload = {"timestamp": datetime.now(UTC).isoformat(), "level": "INFO", "service": "ocean-backend",
               "event": name, "duration_ms": duration, "result": result, "error_code": code,
               "outcome_known": known}
    if op:
        payload.update({k: op[k] for k in ("trace_id", "project_id", "session_id")})
        payload["operation_id"] = op["id"]
    if step:
        payload["rpc_operation_id"] = step
        payload["rpc_method"] = method
    if session:
        payload.update({key: session[key] for key in ("grant_id", "epoch", "generation", "writers_stopped")})
        payload["cleanup_confirmed"] = session["cleanup_confirmed"]
    LOG.info(json.dumps(payload, default=str, separators=(",", ":")))


def safe_code(code):
    return code if code in SAFE_REJECTIONS else "UpstreamRejected"


def valid_revision(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


class Execution:
    def __init__(self, db, settings, operation, client_factory):
        self.db, self.settings, self.op = db, settings, operation
        self.client_factory = client_factory
        self.secrets = settings.secrets
        self.id = operation["id"]
        self.data = self.secrets.decrypt(self.id, operation["input_secret"])
        self.project = db.execute("SELECT * FROM projects WHERE id=%s", (operation["project_id"],)).fetchone()
        self.storage = db.execute("SELECT * FROM storages WHERE id=%s", (self.project["storage_id"],)).fetchone()
        self.session = db.execute("SELECT * FROM sessions WHERE id=%s", (operation["session_id"],)).fetchone()
        self.worker = (db.execute("SELECT * FROM workers WHERE id=%s", (self.session["worker_id"],)).fetchone()
                       if self.session else None)

    def change_session(self, assignments, *params):
        if not self.session:
            raise Recovery("MissingSession")
        self.db.execute("SELECT id FROM projects WHERE id=%s FOR UPDATE", (self.project["id"],))
        updated = self.db.execute(f"""UPDATE sessions SET {assignments}, revision=revision+1
            WHERE id=%s AND revision=%s RETURNING *""",
            (*params, self.session["id"], self.session["revision"])).fetchone()
        if not updated:
            raise Recovery("SessionChanged")
        self.session = updated

    def later(self, seconds=1):
        self.db.execute("""UPDATE operations SET next_attempt_at=clock_timestamp() + %s * interval '1 second'
            WHERE id=%s""", (seconds, self.id))
        raise Pause()

    def file_barrier(self, *, before_only=False):
        rows = self.db.execute("""SELECT id,scope,target,status,created_at FROM operations
            WHERE project_id=%s AND id<>%s AND kind=ANY(%s)
            AND status IN ('Queued','Running','RecoveryRequired')""",
            (self.project["id"], self.id, list(FILES))).fetchall()
        for row in rows:
            if not any(overlaps(path, other) for path in (self.op["scope"], self.op["target"])
                       for other in (row["scope"], row["target"]) if path is not None and other is not None):
                continue
            if row["status"] == "RecoveryRequired":
                raise Recovery("FileOutcomeUnknown")
            if not before_only or (row["created_at"], row["id"]) < (self.op["created_at"], self.id):
                self.later()

    def transport(self, service):
        row = self.storage if service == "storage" else self.worker
        return self.client_factory(self.settings, row, service)

    def acked(self, name):
        return self.db.execute("SELECT 1 FROM rpc_steps WHERE operation_id=%s AND name=%s AND status='Acked'",
                               (self.id, name)).fetchone() is not None

    def rpc(self, name, service, method, data, *, retry=True, deadline=None):
        row = self.db.execute("SELECT * FROM rpc_steps WHERE operation_id=%s AND name=%s",
                              (self.id, name)).fetchone()
        if row is None:
            step_id = uuid4()
            if service == "storage":
                if method in {"grant.create", "grant.renew"}:
                    data = {**data, "operation_id": str(step_id)}
                envelope = storage_envelope(method, data, step_id, self.op["trace_id"])
            else:
                envelope = node_envelope(self.worker, self.session, method, data, step_id, self.op["trace_id"])
            row = self.db.execute("""INSERT INTO rpc_steps
                (id,operation_id,name,service,method,envelope_secret) VALUES (%s,%s,%s,%s,%s,%s)
                RETURNING *""", (step_id, self.id, name, service, method,
                                  self.secrets.encrypt(step_id, envelope))).fetchone()
        step_id = row["id"]
        if row["status"] == "Acked":
            return self.secrets.decrypt(step_id, row["response_secret"])
        if row["status"] == "Rejected":
            raise Rejected(row["error_code"])
        if row["attempts"] and not retry or row["attempts"] >= self.settings.timing.attempts:
            raise Recovery()
        if deadline is not None and time.time() >= deadline:
            raise Recovery("LeaseExpired")
        envelope = self.secrets.decrypt(step_id, row["envelope_secret"])
        attempt = row["attempts"] + 1
        with self.db.transaction():
            self.db.execute("""UPDATE operations SET status='Running',stage=%s,outcome_known=false
                WHERE id=%s""", (name, self.id))
            self.db.execute("""UPDATE rpc_steps SET attempts=attempts+1,status='Sent',outcome_known=false
                WHERE id=%s""", (step_id,))
            self.db.execute("INSERT INTO rpc_attempts (step_id,attempt) VALUES (%s,%s)", (step_id, attempt))
        started = time.monotonic()
        try:
            result = self.transport(service).call(envelope)
        except Uncertain:
            with self.db.transaction():
                self.db.execute("UPDATE rpc_steps SET error_code='OutcomeUnknown' WHERE id=%s", (step_id,))
                self.record_attempt(step_id, attempt, "Unknown", "OutcomeUnknown")
            event("rpc.unconfirmed", op=self.op, step=step_id, method=method, code="OutcomeUnknown", known=False,
                  duration=round((time.monotonic() - started) * 1000), session=self.session)
            if retry and attempt < self.settings.timing.attempts:
                self.later(2 ** attempt)
            raise Recovery() from None
        except Rejected as error:
            code = safe_code(error.code)
            with self.db.transaction():
                self.db.execute("""UPDATE rpc_steps SET status='Rejected',error_code=%s,outcome_known=%s
                    WHERE id=%s""", (code, code in KNOWN_FILE_FAILURES and attempt == 1, step_id))
                self.record_attempt(step_id, attempt, "Rejected", code)
            event("rpc.rejected", op=self.op, step=step_id, method=method, code=code,
                  duration=round((time.monotonic() - started) * 1000), session=self.session)
            raise Rejected(code) from None
        ack = {key: result[key] for key in ("state", "durable", "writers_stopped", "fenced",
            "workspace_durable", "phase", "epoch", "grant_id", "generation", "revision", "expires_at")
            if key in result and isinstance(result[key], (str, int, float, bool, type(None)))}
        with self.db.transaction():
            self.db.execute("""UPDATE rpc_steps SET status='Acked',ack=%s,response_secret=%s,
                error_code=NULL,outcome_known=true WHERE id=%s""",
                (Jsonb(ack), self.secrets.encrypt(step_id, result), step_id))
            self.db.execute("UPDATE operations SET outcome_known=true WHERE id=%s", (self.id,))
            self.record_attempt(step_id, attempt, "Acked", None)
        event("rpc.ack", op=self.op, step=step_id, method=method, result="acknowledged", known=True,
              duration=round((time.monotonic() - started) * 1000), session=self.session)
        return result

    def record_attempt(self, step_id, attempt, status, code):
        self.db.execute("""UPDATE rpc_attempts SET status=%s,error_code=%s,responded_at=clock_timestamp()
            WHERE step_id=%s AND attempt=%s""", (status, code, step_id, attempt))

    def observe(self):
        envelope = node_envelope(self.worker, self.session, "session.status", {}, uuid4(), self.op["trace_id"])
        try:
            result = self.transport("node").call(envelope)
        except Uncertain:
            # The mutation journal retains its known ACK while status is unavailable.
            self.defer_observation()
        except Rejected as error:
            if error.code in {"SessionNotFound", "EpochConflict"}:
                raise Recovery("NodeBindingUnconfirmed") from None
            self.defer_observation()
        if (result.get("epoch") != self.session["epoch"] or result.get("grant_id") != self.session["grant_id"]
                or result.get("session_id") != str(self.session["id"])):
            raise Recovery("NodeBindingUnconfirmed")
        self.db.execute("UPDATE operations SET error_code=NULL WHERE id=%s", (self.id,))
        return result

    def defer_observation(self):
        row = self.db.execute("""UPDATE operations SET observation_attempts=observation_attempts+1,
            error_code='NodeUnavailable' WHERE id=%s RETURNING observation_attempts""", (self.id,)).fetchone()
        if row["observation_attempts"] >= self.settings.timing.attempts:
            raise Recovery("NodeUnavailable")
        self.later(2 ** row["observation_attempts"])

    def done(self, result):
        self.db.execute("""UPDATE operations SET status='Succeeded',stage='completed',result=%s,
            error_code=NULL,outcome_known=true WHERE id=%s""", (Jsonb(result), self.id))

    def failed(self, code, *, recovery=True, known=False):
        with self.db.transaction():
            if self.session and recovery:
                self.db.execute("SELECT id FROM projects WHERE id=%s FOR UPDATE", (self.project["id"],))
                latest = self.db.execute("SELECT * FROM sessions WHERE id=%s", (self.session["id"],)).fetchone()
                if latest["grant_id"] == self.session["grant_id"] and latest["status"] != "Finished":
                    self.session = latest
                    self.change_session("status='RecoveryRequired', reason=%s, phase='closed'", code)
                    self.db.execute("UPDATE directory_locks SET state='Recovery' WHERE session_id=%s", (self.session["id"],))
                    self.db.execute("UPDATE reservations SET state='Recovery' WHERE session_id=%s", (self.session["id"],))
            elif self.session and self.op["kind"] == "session.launch":
                self.change_session("status='Failed', reason=%s, phase='closed'", code)
                self.db.execute("DELETE FROM directory_locks WHERE session_id=%s", (self.session["id"],))
                self.db.execute("DELETE FROM reservations WHERE session_id=%s", (self.session["id"],))
            if self.op["kind"] == "project.create":
                self.db.execute("UPDATE projects SET status=%s WHERE id=%s",
                                ("RecoveryRequired" if recovery else "Failed", self.project["id"]))
            self.db.execute("UPDATE operations SET status=%s,error_code=%s,outcome_known=%s WHERE id=%s",
                            ("RecoveryRequired" if recovery else "Failed", code, known, self.id))
        event("operation.stopped", op=self.op, code=code, known=known, session=self.session)

    def process(self):
        kind = self.op["kind"]
        try:
            if kind == "project.create":
                result = self.rpc("provision", "storage", kind, self.data)
                binding = {}
                for name in ("project", "state"):
                    value = result.get(name)
                    if not isinstance(value, dict) or not isinstance(value.get("dataset"), str):
                        raise Recovery("BindingUnconfirmed")
                    binding[name] = {key: value[key] for key in ("dataset", "guid") if key in value}
                with self.db.transaction():
                    self.db.execute("UPDATE projects SET status='Ready',binding=%s WHERE id=%s",
                                    (Jsonb(binding), self.project["id"]))
                    self.done({"project_id": str(self.project["id"])})
            elif kind in FILES:
                self.file_barrier(before_only=True)
                result = self.rpc("file_mutation", "storage", kind, self.data, retry=False)
                if kind == "file.write" and not valid_revision(result.get("revision")):
                    raise Recovery()
                self.done({"revision": result["revision"]} if kind == "file.write" else {})
            else:
                from .lifecycle import dispatch

                dispatch(self, kind)
        except Pause:
            return
        except Recovery as error:
            self.failed(error.code, known=error.known)
        except Rejected as error:
            if kind in FILES and error.code in KNOWN_FILE_FAILURES:
                self.failed(error.code, recovery=False, known=True)
            elif kind == "session.launch" and error.code in {"NotFound", "InvalidPath", "NotDirectory", "InvalidScope"}:
                step = self.db.execute("SELECT attempts,status FROM rpc_steps WHERE operation_id=%s AND name='grant'",
                                       (self.id,)).fetchone()
                rejected_create = step and step["attempts"] == 1 and step["status"] == "Rejected"
                self.failed(error.code, recovery=not rejected_create, known=bool(rejected_create))
            else:
                self.failed(error.code)


def schedule_renewal(db, settings):
    due = db.execute("""SELECT s.id,s.project_id,p.owner_id FROM sessions s JOIN projects p ON p.id=s.project_id
        WHERE s.status IN ('Running','Saving') AND s.deadline <= %s AND NOT EXISTS (
            SELECT 1 FROM operations o WHERE o.session_id=s.id AND o.kind='session.renew'
            AND o.status IN ('Queued','Running')) AND NOT s.checkpoint_confirmed ORDER BY s.deadline""",
        (time.time() + settings.timing.renew_before,)).fetchall()
    for session in due:
        with db.transaction():
            db.execute("SELECT id FROM projects WHERE id=%s FOR UPDATE", (session["project_id"],))
            insert_operation(db, settings.secrets, session["owner_id"], "renewal", str(uuid4()), "session.renew", {},
                             project=session["project_id"], session=session["id"])


def heartbeat(db, ready):
    db.execute("""INSERT INTO authority_status VALUES (true,%s,clock_timestamp(),pg_backend_pid())
        ON CONFLICT (singleton) DO UPDATE SET ready=excluded.ready,observed_at=excluded.observed_at,
        backend_pid=excluded.backend_pid""", (ready,))


def run(db, settings, stop, client_factory=client):
    from .reconciliation import reconcile

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if not db.execute("SELECT pg_try_advisory_lock(%s) AS locked", (AUTHORITY_LOCK,)).fetchone()["locked"]:
        event("authority.already_running")
        return
    try:
        heartbeat(db, False)
        next_observation = 0
        while not stop.is_set():
            if time.monotonic() >= next_observation:
                reconcile(db, settings, client_factory)
                next_observation = time.monotonic() + settings.timing.observe_interval
            heartbeat(db, True)
            schedule_renewal(db, settings)
            row = db.execute("""SELECT * FROM operations WHERE status IN ('Queued','Running')
                AND next_attempt_at<=clock_timestamp() ORDER BY (kind='session.renew') DESC,
                created_at,id LIMIT 1""").fetchone()
            if row:
                Execution(db, settings, row, client_factory).process()
            else:
                stop.wait(0.5)
    finally:
        if not db.closed:
            heartbeat(db, False)
            db.execute("SELECT pg_advisory_unlock(%s)", (AUTHORITY_LOCK,))
