import math
import re
import time
from uuid import UUID, uuid4

from .rpc import Rejected, Uncertain, storage_envelope
from .worker import Recovery


def require(condition, code="AcknowledgementUnconfirmed"):
    if not condition:
        raise Recovery(code)


def generation_id(value):
    try:
        parsed = UUID(value)
    except (ValueError, TypeError, AttributeError):
        raise Recovery("InvalidGeneration") from None
    require(str(parsed) == value, "InvalidGeneration")
    return parsed


def valid_timestamp(value):
    return type(value) in (int, float) and math.isfinite(value)


def grant_available(execution, grant=None):
    row = execution.db.execute("""SELECT r.id FROM rpc_steps r JOIN operations o ON o.id=r.operation_id
        WHERE o.session_id=%s AND r.name='grant' AND r.status='Acked'
        ORDER BY o.created_at DESC LIMIT 1""", (execution.session["id"],)).fetchone()
    require(row is not None, "GrantBindingUnconfirmed")
    request = storage_envelope("grant.result", {"operation_id": str(row["id"])}, uuid4(), execution.op["trace_id"])
    try:
        current = execution.transport("storage").call(request)
    except Uncertain:
        execution.defer_observation()
    require(current.get("grant_id") == execution.session["grant_id"]
            and current.get("epoch") == execution.session["epoch"]
            and (grant is None or current == grant), "GrantBindingUnconfirmed")


def launch(execution, restore):
    session = execution.session
    require(session["status"] == "Launching", "InvalidSessionState")
    execution.file_barrier(before_only=True)
    if not execution.acked("grant"):
        require(execution.storage["enabled"] and execution.worker["enabled"], "PlacementDisabled")
        if not execution.worker["ready"] or not execution.storage["ready"]:
            execution.defer_observation()
    grant = execution.rpc("grant", "storage", "grant.create", {
        "project_id": str(session["project_id"]), "directory": session["scope"],
        "session_id": str(session["id"]), "node_cn": execution.worker["node_id"],
        "native_session_id": session["native_id"], "agent_type": session["agent_type"],
        "harness_version": session["harness_version"], "config_paths": [],
        "ttl_seconds": execution.settings.timing.ttl,
    })
    require(set(grant) == {"grant_id", "token", "epoch", "expires_at", "generation"}
            and isinstance(grant["grant_id"], str) and re.fullmatch(r"[0-9a-f]{32}", grant["grant_id"])
            and isinstance(grant["token"], str) and 20 <= len(grant["token"]) <= 512
            and type(grant["epoch"]) is int and grant["epoch"] > 0 and valid_timestamp(grant["expires_at"]))
    require(grant["generation"] == (str(session["generation"]) if restore else None), "GenerationChanged")
    require(grant["epoch"] == (execution.data["previous_epoch"] + 1 if restore else 1), "EpochConflict")
    require(time.time() < grant["expires_at"], "LeaseExpired")
    if not session["grant_id"]:
        with execution.db.transaction():
            execution.change_session("grant_id=%s, epoch=%s, deadline=%s, grant_secret=%s",
                                     grant["grant_id"], grant["epoch"], grant["expires_at"],
                                     execution.secrets.encrypt(session["id"], grant))
    else:
        require(session["grant_id"] == grant["grant_id"] and session["epoch"] == grant["epoch"])
    grant_available(execution, grant)
    prepared = execution.rpc("prepare", "node", "session.prepare",
                             {"grant": grant, "restore": restore, "native_session_id": session["native_id"]},
                             deadline=grant["expires_at"])
    require(prepared.get("state") == "Prepared" and prepared.get("generation") == grant["generation"])
    if not execution.acked("start"):
        current = execution.observe()
        require(current.get("state") in {"Prepared", "Running"}, "NodeNotPrepared")
    started = execution.rpc("start", "node", "session.start", {}, deadline=grant["expires_at"])
    require(started.get("state") == "Running")
    grant_available(execution, grant)
    require(execution.observe().get("state") == "Running" and time.time() < grant["expires_at"], "NodeNotRunning")
    with execution.db.transaction():
        execution.change_session("status='Running', phase='browser', reason=NULL, observed_at=clock_timestamp()")
        execution.done({"session_id": str(session["id"]), "epoch": grant["epoch"], "restored": restore})


def turn(execution):
    session = execution.session
    require(session["status"] == "Running" and session["deadline"] and time.time() < session["deadline"],
            "SessionUnavailable")
    execution.file_barrier()
    grant_available(execution)
    require(execution.observe().get("state") == "Running", "NodeNotRunning")
    if session["phase"] == "closing":
        phase = execution.rpc("agent_phase", "storage", "grant.phase",
                              {"grant_id": session["grant_id"], "phase": "agent"}, deadline=session["deadline"])
        require(phase.get("phase") == "agent")
        with execution.db.transaction():
            execution.change_session("phase='agent'")
    require(execution.session["phase"] == "agent", "WriterPhaseUnconfirmed")
    result = execution.rpc("turn", "node", "session.turn", {"text": execution.data["text"]},
                           deadline=session["deadline"])
    require(result.get("workspace_durable") is True and isinstance(result.get("turn_id"), str))
    require(execution.observe().get("state") == "Running" and time.time() < session["deadline"], "NodeNotRunning")
    with execution.db.transaction():
        execution.change_session("observed_at=clock_timestamp()")
        execution.done({"turn_id": str(generation_id(result["turn_id"])), "workspace_durable": True})


def save(execution):
    session = execution.session
    require(session["status"] == "Saving", "InvalidSessionState")
    execution.file_barrier()
    if not session["writers_stopped"]:
        try:
            stopped = execution.rpc("quiesce", "node", "session.quiesce", {})
        except Rejected as error:
            if error.code != "OutcomeUnknown":
                raise
            stopped = execution.observe()
            require(stopped.get("state") == "Quiesced")
        require(stopped.get("writers_stopped") is True)
        with execution.db.transaction():
            execution.change_session("writers_stopped=true, phase='closed', observed_at=clock_timestamp()")
    if not execution.session["checkpoint_confirmed"]:
        try:
            checkpoint = execution.rpc("checkpoint", "node", "session.checkpoint", {}, deadline=session["deadline"])
        except Rejected as error:
            observed = execution.observe()
            if observed.get("state") == "SaveFailed":
                raise Recovery("SaveFailed", known=True) from None
            if error.code != "OutcomeUnknown" or observed.get("state") != "Saved":
                raise
            checkpoint = observed
        require(checkpoint.get("durable") is True and checkpoint.get("state") == "Saved")
        generation = generation_id(checkpoint.get("generation"))
        with execution.db.transaction():
            execution.change_session("generation=%s, checkpoint_confirmed=true", generation)
    generation = str(execution.session["generation"])
    if not execution.session["cleanup_confirmed"]:
        try:
            finished = execution.rpc("finish", "node", "session.finish", {"generation": generation})
        except Rejected as error:
            if error.code != "OutcomeUnknown":
                raise
            finished = execution.observe()
        require(finished.get("state") == "Finished" and finished.get("generation") == generation)
        current = execution.observe()
        require(current.get("state") == "Finished" and current.get("generation") == generation)
        with execution.db.transaction():
            execution.change_session("cleanup_confirmed=true, observed_at=clock_timestamp()")
    fenced = execution.rpc("revoke", "storage", "grant.revoke", {"grant_id": session["grant_id"]})
    require(fenced.get("fenced") is True)
    with execution.db.transaction():
        execution.change_session("status='Finished', fenced=true, grant_secret=NULL, deadline=NULL, reason=NULL")
        execution.db.execute("DELETE FROM reservations WHERE session_id=%s", (session["id"],))
        execution.db.execute("DELETE FROM directory_locks WHERE session_id=%s", (session["id"],))
        execution.done({"generation": generation, "durable": True, "cleanup_confirmed": True, "fenced": True})


def renew(execution):
    session = execution.session
    if session["status"] not in {"Running", "Saving"} or session["checkpoint_confirmed"]:
        execution.done({"renewed": False})
        return
    deadline = session["deadline"]
    require(deadline and time.time() < deadline, "LeaseExpired")
    require(execution.observe().get("state") in {"Running", "Quiesced"}, "NodeLeaseUnconfirmed")
    storage = execution.rpc("storage_renew", "storage", "grant.renew", {
        "grant_id": session["grant_id"], "session_id": str(session["id"]),
        "epoch": session["epoch"], "ttl_seconds": execution.settings.timing.ttl,
    }, deadline=deadline)
    expires = storage.get("expires_at")
    require(valid_timestamp(expires) and expires > deadline, "StorageLeaseUnconfirmed")
    node = execution.rpc("node_renew", "node", "session.lease_update", {}, deadline=deadline)
    require(node.get("expires_at") == expires and node.get("epoch") == session["epoch"]
            and node.get("grant_id") == session["grant_id"] and time.time() < deadline, "NodeLeaseUnconfirmed")
    require(execution.observe().get("state") in {"Running", "Quiesced"} and time.time() < deadline,
            "NodeLeaseUnconfirmed")
    with execution.db.transaction():
        execution.change_session("deadline=%s, observed_at=clock_timestamp()", expires)
        execution.done({"renewed": True})


def dispatch(execution, kind):
    if kind in {"session.launch", "session.resume"}:
        launch(execution, kind == "session.resume")
    elif kind == "session.turn":
        turn(execution)
    elif kind == "session.save":
        save(execution)
    elif kind == "session.renew":
        renew(execution)
    else:
        raise Recovery("UnsupportedOperation", known=True)
