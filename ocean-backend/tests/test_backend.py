import base64
import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from ocean_backend import api
from ocean_backend.commands import configure_registry
from ocean_backend.config import Settings, Timing
from ocean_backend.core import AUTHORITY_LOCK, Problem, Secrets, connect, overlaps, path_parts
from ocean_backend.reconciliation import reconcile
from ocean_backend.worker import Execution, heartbeat, run, schedule_renewal
from tests.crash_child import EXTERNAL_FIELDS
from tests.doubles import Services

ISSUER = "https://clerk.example"
API = "/api/v1"


class Verifier:
    def subject(self, token):
        if token not in {"user_owner", "user_other"}:
            raise Problem("Unauthenticated", 401)
        return token


@pytest.fixture
def lab(monkeypatch):
    base = os.environ.get("OCEAN_TEST_DSN")
    if not base:
        pytest.skip("OCEAN_TEST_DSN must point to a disposable PostgreSQL database")
    schema = "ocean_test_" + uuid4().hex
    with connect(base) as connection:
        connection.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    dsn = make_conninfo(base, options=f"-csearch_path={schema}")
    from psycopg import connect as transactional_connect

    engine = create_engine("postgresql+psycopg://", poolclass=NullPool,
                           creator=lambda: transactional_connect(dsn))
    try:
        config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
        with engine.connect() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
        with connect(dsn) as db:
            settings = Settings(dsn, Secrets(b"x" * 32), ISSUER, ("https://app.example",), None,
                {"storage": {"cert": "storage.crt"}, "node": {"cert": "node.crt"}},
                {"test": {"live": 2**20, "state": 2**20, "total": 2**21}}, Timing())
            configure_registry(db, settings, {"storages": [{"id": "storage", "endpoint": "https://storage.example:8443",
                "tls_ref": "storage", "enabled": True}], "workers": [{"id": "worker", "node_id": "ocean-node-test",
                "endpoint": "https://node.example:9443", "tls_ref": "node", "enabled": True, "slots": 1,
                "storages": ["storage"]}]})
            service = Services()
            monkeypatch.setattr(api, "client", service.factory)
            reconcile(db, settings, service.factory)
            db.execute("SELECT pg_advisory_lock(%s)", (AUTHORITY_LOCK,))
            heartbeat(db, True)
            with TestClient(api.create_app(settings, Verifier())) as http:
                yield Lab(db, settings, service, http)
    finally:
        engine.dispose()
        with connect(base) as connection:
            connection.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


class Lab:
    def __init__(self, db, settings, service, http):
        self.db, self.settings, self.service, self.http = db, settings, service, http

    def request(self, method, path, *, key=None, user="user_owner", **kwargs):
        headers = {"Authorization": "Bearer " + user}
        if method in {"POST", "PUT", "DELETE"}:
            headers["Idempotency-Key"] = key or str(uuid4())
        return self.http.request(method, API + path, headers=headers, **kwargs)

    def accept(self, method, path, **kwargs):
        response = self.request(method, path, **kwargs)
        assert response.status_code == 202, response.text
        return response.json()["operation_id"]

    def operation(self, identifier):
        return self.request("GET", f"/operations/{identifier}").json()

    def step(self, operation):
        row = self.db.execute("SELECT * FROM operations WHERE id=%s", (operation,)).fetchone()
        Execution(self.db, self.settings, row, self.service.factory).process()
        return self.operation(operation) if row["kind"] != "session.renew" else self.db.execute(
            "SELECT status,error_code FROM operations WHERE id=%s", (operation,)).fetchone()

    def complete(self, operation):
        for _ in range(8):
            result = self.step(operation)
            if result["status"] not in {"Queued", "Running"}:
                return result
        raise AssertionError("operation did not reach a terminal stage")

    def project(self):
        op = self.accept("POST", "/projects", json={"name": "project", "quota_policy": "test"})
        return self.complete(op)["result"]["project_id"]

    def launch(self, project, path="a"):
        op = self.accept("POST", f"/projects/{project}/sessions", json={"path": path})
        return self.complete(op)["result"]["session_id"]


def test_path_and_timing():
    assert overlaps("", "a/b") and overlaps("a", "a/b") and not overlaps("a", "ab")
    assert path_parts("a/b") == ("a", "b")
    for path in ("../a", "a//b", "a/.agents", "C:/a", "a\\b", "/a", "a/"):
        with pytest.raises(Problem):
            path_parts(path)
    with pytest.raises(ValueError):
        Timing(ttl=30, renew_before=10)


def test_ownership_idempotency_and_cas(lab):
    payload = {"name": "first", "quota_policy": "test"}
    operation = lab.accept("POST", "/projects", key="same", json=payload)
    assert lab.accept("POST", "/projects", key="same", json=payload) == operation
    assert lab.request("POST", "/projects", key="same", json={**payload, "name": "other"}).status_code == 409
    project = lab.complete(operation)["result"]["project_id"]
    file = f"/projects/{project}/files/content?path=a/file"
    body = {"content": base64.b64encode(b"unique file contents").decode(), "expected_revision": None}
    write = lab.accept("PUT", file, json=body)
    assert lab.complete(write)["status"] == "Succeeded"
    conflict = lab.accept("PUT", file, json={**body, "content": "Yg=="})
    assert lab.complete(conflict)["error"]["code"] == "RevisionConflict"
    assert lab.request("GET", file).json()["content"] == body["content"]
    stat = lab.request("GET", f"/projects/{project}/files/stat?path=a/file").json()
    assert stat["revision"] == lab.operation(write)["result"]["revision"]
    session = lab.launch(project)
    for route in (f"/projects/{project}", file, f"/sessions/{session}", f"/operations/{operation}"):
        assert lab.request("GET", route, user="user_other").status_code == 404
    assert lab.request("PUT", file, user="user_other", json=body).status_code == 404
    assert lab.request("POST", f"/sessions/{session}/save", user="user_other").status_code == 404


@pytest.mark.parametrize("same_project", [True, False])
def test_real_postgres_contention(lab, same_project):
    first = lab.project()
    second = first if same_project else lab.project()
    barrier = threading.Barrier(2)

    def race(args):
        project, scope = args
        barrier.wait(timeout=10)
        return lab.request("POST", f"/projects/{project}/sessions", json={"path": scope})

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(race, [(first, "a"), (second, "a/b")]))
    assert sorted(response.status_code for response in results) == [202, 409]
    assert next(r for r in results if r.status_code == 409).json()["code"] == (
        "DirectoryLocked" if same_project else "NoWorkerCapacity")
    assert lab.db.execute("SELECT count(*) AS n FROM reservations").fetchone()["n"] == 1


def test_lost_acks_and_full_restore(lab, caplog):
    project = lab.project()
    lab.service.drop.add("grant.create")
    session = lab.launch(project)
    assert len(lab.service.grants) == 1
    grants = [env for _, method, env in lab.service.calls if method == "grant.create"]
    assert len(grants) == 2 and grants[0] == grants[1]
    lab.service.drop.add("session.turn")
    turn = lab.accept("POST", f"/sessions/{session}/turns", json={"text": "private test input"})
    assert lab.complete(turn)["status"] == "Succeeded"
    assert lab.service.turns == 1
    lab.service.drop.add("grant.revoke")
    save = lab.accept("POST", f"/sessions/{session}/save")
    assert lab.step(save)["status"] == "Running"
    saved = lab.request("GET", f"/sessions/{session}").json()
    assert saved["checkpoint_confirmed"] and saved["cleanup_confirmed"] and not saved["fenced"]
    assert lab.db.execute("SELECT count(*) AS n FROM directory_locks").fetchone()["n"] == 1
    assert lab.complete(save)["result"]["fenced"]
    resume = lab.accept("POST", f"/sessions/{session}/resume")
    assert lab.complete(resume)["result"] == {"session_id": session, "epoch": 2, "restored": True}
    assert len(set(lab.service.containers)) == 2
    assert len(lab.service.grants) == 2
    public = str(lab.operation(turn)) + str(lab.request("GET", f"/sessions/{session}").json())
    journal = str(lab.db.execute("SELECT ack,error_code FROM rpc_steps").fetchall())
    for private in ("private test input", "scoped-secret-token", "/secret-host/path"):
        assert private not in public + journal + caplog.text


def test_unknown_autosave_keeps_writer_barrier(lab):
    project = lab.project()
    session = lab.launch(project)
    file = f"/projects/{project}/files/content?path=a/file"
    lab.service.drop.add("file.write")
    write = lab.accept("PUT", file, json={"content": "YQ==", "expected_revision": None})
    turn = lab.accept("POST", f"/sessions/{session}/turns", json={"text": "test"})
    assert lab.complete(write)["error"]["code"] == "OutcomeUnknown"
    assert lab.complete(turn)["error"]["code"] == "FileOutcomeUnknown"
    assert all(method != "grant.phase" for _, method, _ in lab.service.calls)
    assert lab.request("PUT", file, json={"content": "Yg==", "expected_revision": None}).status_code == 409


def test_renewal_ack_retries_and_expiry(lab):
    project = lab.project()
    session = lab.launch(project)
    lab.db.execute("UPDATE sessions SET deadline=%s WHERE id=%s", (time.time() + 100, session))
    lab.service.drop.update({"grant.renew", "session.lease_update"})
    schedule_renewal(lab.db, lab.settings)
    operation = lab.db.execute("SELECT id FROM operations WHERE kind='session.renew'").fetchone()["id"]
    assert lab.complete(operation)["status"] == "Succeeded"
    for name in ("grant.renew", "session.lease_update"):
        first, second = [env for _, method, env in lab.service.calls if method == name]
        assert first == second
    assert lab.db.execute("SELECT deadline FROM sessions WHERE id=%s", (session,)).fetchone()["deadline"] > time.time() + 1200
    lab.db.execute("UPDATE sessions SET deadline=%s WHERE id=%s", (time.time() - 1, session))
    schedule_renewal(lab.db, lab.settings)
    operation = lab.db.execute("SELECT id FROM operations WHERE kind='session.renew' ORDER BY created_at DESC LIMIT 1").fetchone()["id"]
    assert lab.complete(operation)["error_code"] == "LeaseExpired"
    assert lab.db.execute("SELECT count(*) AS n FROM reservations").fetchone()["n"] == 1


def test_save_failed_recovery_preserves_slot(lab):
    project = lab.project()
    session = lab.launch(project)
    lab.service.checkpoint_fail = True
    save = lab.accept("POST", f"/sessions/{session}/save")
    assert lab.complete(save)["error"]["code"] == "SaveFailed"
    assert lab.request("GET", f"/sessions/{session}").json()["writers_stopped"]
    assert lab.db.execute("SELECT state FROM reservations").fetchone()["state"] == "Recovery"
    lab.service.checkpoint_fail = False
    retry = lab.accept("POST", f"/sessions/{session}/save")
    assert lab.complete(retry)["status"] == "Succeeded"
    ids = [env["operation_id"] for _, method, env in lab.service.calls if method == "session.checkpoint"]
    assert len(set(ids)) == 2


def test_no_podman_fallback(lab):
    with pytest.raises(ValueError):
        configure_registry(lab.db, lab.settings, {"storages": [], "workers": [{"id": "trial", "node_id": "other",
            "endpoint": "https://node.example:9444", "tls_ref": "node", "enabled": True, "slots": 1,
            "storages": ["storage"]}]})


@pytest.mark.parametrize("point", ["before_send", "after_effect"])
def test_process_crash_grant_intent_and_reservation(lab, tmp_path, point):
    project = lab.project()
    operation = lab.accept("POST", f"/projects/{project}/sessions", json={"path": "a"})
    state = tmp_path / "fake-storage.json"
    result = subprocess.run([sys.executable, "-m", "tests.crash_child", operation, point, str(state), "grant.create"],
                            env={**os.environ, "OCEAN_TEST_CHILD_DSN": lab.settings.dsn},
                            timeout=20, capture_output=True)
    assert result.returncode == 72, result.stderr.decode(errors="replace")
    step = lab.db.execute("SELECT * FROM rpc_steps WHERE operation_id=%s", (operation,)).fetchone()
    assert step["status"] == "Sent" and step["attempts"] == 1 and not step["outcome_known"]
    assert lab.db.execute("SELECT count(*) AS n FROM directory_locks").fetchone()["n"] == 1
    assert lab.db.execute("SELECT count(*) AS n FROM reservations").fetchone()["n"] == 1
    request = lab.settings.secrets.decrypt(step["id"], step["envelope_secret"])
    if point == "after_effect":
        external = json.loads(state.read_text(encoding="utf-8"))
        lab.service.grants.update(external["grants"])
        lab.service.grant_operations.update(external["grant_operations"])
        assert request == external["envelope"]
    else:
        assert not state.exists()
    with connect(lab.settings.dsn) as restarted:
        reconcile(restarted, lab.settings, lab.service.factory)
        row = restarted.execute("SELECT * FROM operations WHERE id=%s", (operation,)).fetchone()
        Execution(restarted, lab.settings, row, lab.service.factory).process()
    assert lab.operation(operation)["status"] == "Succeeded"
    assert lab.db.execute("SELECT attempts FROM rpc_steps WHERE id=%s", (step["id"],)).fetchone()["attempts"] == 2
    assert [env for _, method, env in lab.service.calls if method == "grant.create"] == [request]
    assert len(lab.service.grants) == 1


def test_storage_restart_and_node_outage_keep_locks(lab):
    project = lab.project()
    session = lab.launch(project)
    lab.service.reject["/v1/inventory"] = "ReconciliationRequired"
    reconcile(lab.db, lab.settings, lab.service.factory)
    assert lab.db.execute("SELECT count(*) AS n FROM directory_locks").fetchone()["n"] == 1
    assert lab.request("POST", f"/projects/{project}/sessions", json={"path": "a/b"}).status_code == 409
    del lab.service.reject["/v1/inventory"]
    for grant in lab.service.grants.values():
        grant["active"] = False
    reconcile(lab.db, lab.settings, lab.service.factory)
    assert lab.request("GET", f"/sessions/{session}").json()["status"] == "RecoveryRequired"
    assert lab.db.execute("SELECT count(*) AS n FROM reservations").fetchone()["n"] == 1


def test_authority_disconnect_closes_new_mutations(lab):
    lab.db.execute("SELECT pg_advisory_unlock(%s)", (AUTHORITY_LOCK,))
    reply = lab.request("POST", "/projects", json={"name": "project", "quota_policy": "test"})
    assert reply.status_code == 503
    assert reply.json()["code"] == "OrchestrationUnavailable"


@pytest.mark.parametrize("method,checkpoint,cleanup", [("session.checkpoint", False, False),
    ("session.finish", True, False), ("grant.revoke", True, True)])
def test_process_crash_between_save_stages(lab, tmp_path, method, checkpoint, cleanup):
    project = lab.project()
    session = lab.launch(project)
    operation = lab.accept("POST", f"/sessions/{session}/save")
    state = tmp_path / "fixture.json"
    state.write_text(json.dumps({name: getattr(lab.service, name) for name in EXTERNAL_FIELDS}), encoding="utf-8")
    process = subprocess.run([sys.executable, "-m", "tests.crash_child", operation, "after_effect", str(state), method],
                             env={**os.environ, "OCEAN_TEST_CHILD_DSN": lab.settings.dsn},
                             timeout=20, capture_output=True)
    assert process.returncode == 72, process.stderr.decode(errors="replace")
    current = lab.request("GET", f"/sessions/{session}").json()
    assert current["status"] == "Saving" and current["writers_stopped"] and not current["fenced"]
    assert current["checkpoint_confirmed"] is checkpoint and current["cleanup_confirmed"] is cleanup
    assert lab.db.execute("SELECT count(*) AS n FROM directory_locks").fetchone()["n"] == 1
    external = json.loads(state.read_text(encoding="utf-8"))
    for name in EXTERNAL_FIELDS:
        setattr(lab.service, name, external[name])
    assert lab.complete(operation)["status"] == "Succeeded"
    assert [envelope for _, rpc, envelope in lab.service.calls if rpc == method] == [external["envelope"]]
    current = lab.request("GET", f"/sessions/{session}").json()
    assert current["status"] == "Finished" and current["fenced"]
    assert lab.db.execute("SELECT count(*) AS n FROM directory_locks").fetchone()["n"] == 0


def test_storage_only_renewal_cannot_revive_expired_node(lab):
    session = lab.launch(lab.project())
    old_deadline = time.time() + 100
    lab.db.execute("UPDATE sessions SET deadline=%s WHERE id=%s", (old_deadline, session))
    lab.service.sessions[session]["expires_at"] = old_deadline
    lab.service.drop.add("grant.renew")
    schedule_renewal(lab.db, lab.settings)
    operation = lab.db.execute("SELECT id FROM operations WHERE kind='session.renew'").fetchone()["id"]
    assert lab.step(operation)["status"] == "Running"
    grant = lab.service.sessions[session]["grant_id"]
    assert lab.service.grants[grant]["expires_at"] > old_deadline
    expired = time.time() - 1
    lab.db.execute("UPDATE sessions SET deadline=%s WHERE id=%s", (expired, session))
    lab.service.sessions[session]["expires_at"] = expired
    assert lab.complete(operation)["error_code"] == "LeaseExpired"
    assert all(rpc != "session.lease_update" for _, rpc, _ in lab.service.calls)
    assert lab.request("GET", f"/sessions/{session}").json()["status"] == "RecoveryRequired"


def test_background_worker_consumes_durable_queue(lab):
    lab.db.execute("SELECT pg_advisory_unlock(%s)", (AUTHORITY_LOCK,))
    stop = threading.Event()

    def background():
        with connect(lab.settings.dsn) as connection:
            run(connection, lab.settings, stop, lab.service.factory)

    def wait_for(read, condition):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            value = read()
            if condition(value):
                return value
            time.sleep(0.05)
        raise AssertionError("worker did not reach expected state")

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(background)
        try:
            wait_for(lambda: lab.http.get("/ready"), lambda response: response.status_code == 200)
            op = lab.accept("POST", "/projects", json={"name": "background", "quota_policy": "test"})
            row = wait_for(lambda: lab.operation(op), lambda row: row["status"] == "Succeeded")
            assert row["result"]["project_id"] in lab.service.projects
        finally:
            stop.set()
            future.result(timeout=10)
    assert lab.http.get("/ready").status_code == 503
