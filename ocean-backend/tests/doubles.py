import base64
import time
from copy import deepcopy
from uuid import uuid4

from ocean_backend.core import checksum
from ocean_backend.rpc import Rejected, Uncertain


class Services:
    def __init__(self):
        self.projects = {}
        self.grants = {}
        self.grant_operations = {}
        self.renewals = {}
        self.sessions = {}
        self.node_operations = {}
        self.files = {}
        self.calls = []
        self.drop = set()
        self.reject = {}
        self.checkpoint_fail = False
        self.generation = {}
        self.containers = []
        self.turns = 0

    def factory(self, settings, row, service):
        owner = self

        class Transport:
            def call(self, envelope=None, *, path="/v1/rpc"):
                return owner.call(service, envelope, path)

        return Transport()

    def call(self, service, envelope, path):
        method = envelope["operation"] if envelope else path
        self.calls.append((service, method, deepcopy(envelope)))
        if method in self.reject:
            raise Rejected(self.reject[method])
        result = self.storage(method, envelope["data"]) if service == "storage" else self.node(method, envelope)
        if method in self.drop:
            self.drop.remove(method)
            raise Uncertain()
        return deepcopy(result)

    def storage(self, method, data):
        if method == "ready":
            return {"status": "ready"}
        if method == "project.list":
            return {"projects": [{"id": identifier, "owner": owner, "status": "ready"}
                                 for identifier, owner in self.projects.items()]}
        if method == "project.create":
            self.projects[data["project_id"]] = data["owner_id"]
            return {name: {"dataset": name, "guid": "1", "path": "/secret-host/path"} for name in ("project", "state")}
        if method == "grant.create":
            if data["operation_id"] not in self.grant_operations:
                session = data["session_id"]
                epoch = self.sessions.get(session, {}).get("epoch", 0) + 1
                grant = {"epoch": epoch, "grant_id": uuid4().hex, "token": "scoped-secret-token-do-not-log",
                         "expires_at": time.time() + data["ttl_seconds"], "generation": self.generation.get(session)}
                self.grant_operations[data["operation_id"]] = grant
                self.grants[grant["grant_id"]] = {"active": True, "phase": "browser", "expires_at": grant["expires_at"]}
            return self.storage("grant.result", data)
        if method == "grant.result":
            grant = self.grant_operations[data["operation_id"]]
            if not self.grants[grant["grant_id"]]["active"]:
                raise Rejected("GrantUnavailable")
            return grant
        if method == "grant.revoke":
            self.grants[data["grant_id"]]["active"] = False
            return {"fenced": True}
        if method == "grant.phase":
            self.grants[data["grant_id"]]["phase"] = data["phase"]
            return {"phase": data["phase"]}
        if method == "grant.renew":
            if data["operation_id"] not in self.renewals:
                self.renewals[data["operation_id"]] = time.time() + data["ttl_seconds"]
            expires = self.renewals[data["operation_id"]]
            self.grants[data["grant_id"]]["expires_at"] = expires
            return {"expires_at": expires}
        if method == "file.mkdir":
            return {"ok": True}
        key = (data["project_id"], data["path"])
        if method == "file.write":
            old = self.files.get(key)
            if data["expected_revision"] != (old["revision"] if old else None):
                raise Rejected("RevisionConflict")
            revision = checksum(base64.b64decode(data["content"]))
            self.files[key] = {"content": data["content"], "revision": revision}
            return {"revision": revision}
        if method == "file.read":
            return self.files[key]
        if method == "file.stat":
            return {"type": "file", "size": len(base64.b64decode(self.files[key]["content"])),
                    "mode": 0o600, "mtime_ns": 1}
        raise AssertionError(method)

    def node(self, method, envelope):
        if method == "/v1/inventory":
            return {"node_id": "ocean-node-test", "accepting": True, "reconciled": True, "orphan_count": 0,
                    "sessions": list(self.sessions.values()), "capabilities": {"engine": "docker", "lease_update": True,
                    "storage_protocol": "ocean-zfs-rpc-v1", "storage_identity": "ocean-node-test",
                    "storage_endpoint": "https://storage.example:8443", "capacity": {"max_sessions": 1},
                    "harnesses": [{"agent": "ocean-test", "version": "test-v1"}]}}
        identifier, step = envelope["session_id"], envelope["operation_id"]
        old = self.sessions.get(identifier)
        if method == "session.status":
            if not old or old["epoch"] != envelope["epoch"] or old["grant_id"] != envelope["grant_id"]:
                raise Rejected("SessionNotFound")
            if old["expires_at"] <= time.time() and old["state"] in {"Running", "Quiesced"}:
                old.update(state="RecoveryRequired", writers_stopped=True)
            return {key: value for key, value in old.items() if key != "expires_at"}
        if step in self.node_operations:
            original, response = self.node_operations[step]
            assert envelope == original
            return response
        data = envelope["data"]
        if method == "session.prepare":
            assert data["restore"] == (data["grant"]["generation"] is not None)
            old = {"session_id": identifier, "grant_id": envelope["grant_id"], "epoch": envelope["epoch"],
                   "state": "Prepared", "generation": data["grant"]["generation"],
                   "expires_at": data["grant"]["expires_at"], "writers_stopped": True}
            self.sessions[identifier] = old
        elif method == "session.start":
            self.containers.append(uuid4())
            old.update(state="Running", writers_stopped=False)
        elif method == "session.turn":
            assert self.grants[old["grant_id"]]["phase"] == "agent"
            self.turns += 1
        elif method == "session.quiesce":
            old.update(state="Quiesced", writers_stopped=True)
        elif method == "session.checkpoint":
            if self.checkpoint_fail:
                old.update(state="SaveFailed")
                raise Rejected("OperationFailed")
            generation = self.generation.setdefault(identifier, str(uuid4()))
            old.update(state="Saved", generation=generation, durable=True)
        elif method == "session.finish":
            assert old["generation"] == data["generation"]
            old.update(state="Finished")
        elif method == "session.lease_update":
            grant = self.grants[old["grant_id"]]
            if not grant["active"] or old["expires_at"] <= time.time():
                raise Rejected("GrantExpired")
            old.update(expires_at=grant["expires_at"])
        else:
            raise AssertionError(method)
        response = dict(old)
        if method == "session.turn":
            response.update(turn_id=step, workspace_durable=True)
        self.node_operations[step] = (deepcopy(envelope), response)
        return response
