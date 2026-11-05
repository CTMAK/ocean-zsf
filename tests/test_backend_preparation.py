"""Durable control protocol tests; FakeControl is not ZFS verification."""
import concurrent.futures
import json
import os
import uuid
import unittest
from unittest.mock import patch

from tests import test_storage as baseline
from ocean_zfs.service import Service


class PreparationTests(unittest.TestCase):
    setUp = baseline.StorageTests.setUp
    tearDown = baseline.StorageTests.tearDown
    call = baseline.StorageTests.call
    node = baseline.StorageTests.node
    assert_code = baseline.StorageTests.assert_code
    def payload(self):
        return dict(operation_id=str(uuid.uuid4()), project_id="p1", directory="Backend",
                    session_id=str(uuid.uuid4()), node_cn="ocean-node-test",
                    native_session_id="test", agent_type="test", harness_version="1", ttl_seconds=60)

    def test_concurrent_create_lost_response_conflict_and_lookup(self):
        data = self.payload()
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.call("grant.create", **data), range(16)))
        self.assertTrue(all(r == results[0] for r in results))
        self.assertEqual(1, self.s.db.execute("SELECT count(*) FROM grants").fetchone()[0])
        self.assertEqual(results[0], self.call("grant.result", operation_id=data["operation_id"]))
        self.assert_code("OperationConflict", lambda: self.call("grant.create", **{**data, "ttl_seconds": 61}))
        self.assert_code("Forbidden", lambda: self.s.request("ocean-node-test", "grant.result", {"operation_id": data["operation_id"]}))
        self.call("grant.revoke", grant_id=results[0]["grant_id"])
        self.assert_code("GrantUnavailable", lambda: self.call("grant.create", **data))
        self.assertEqual("{}", self.s.db.execute("SELECT response FROM grant_operations").fetchone()[0])

    def test_restart_after_commit_never_reissues_token(self):
        data = self.payload()
        self.call("grant.create", **data)
        self.s.close()
        self.s = Service(self.base / "metadata.db", self.control, clock=lambda: self.clock[0], mount_check=lambda _: True)
        self.assert_code("GrantUnavailable", lambda: self.call("grant.result", operation_id=data["operation_id"]))
        self.assert_code("GrantUnavailable", lambda: self.call("grant.create", **data))
        self.assertEqual(1, self.s.db.execute("SELECT count(*) FROM grants").fetchone()[0])
        self.assertEqual(0o600, os.stat(self.base / "metadata.db").st_mode & 0o777)

    def test_rollback_before_commit_allows_same_id(self):
        data = self.payload()
        self.s.db.execute("CREATE TRIGGER fail_operation BEFORE INSERT ON grant_operations BEGIN SELECT RAISE(ABORT,'injected'); END")
        with self.assertRaises(Exception):
            self.call("grant.create", **data)
        self.assertEqual(0, self.s.db.execute("SELECT count(*) FROM grants").fetchone()[0])
        self.assertEqual(0, self.s.db.execute("SELECT count(*) FROM sessions").fetchone()[0])
        self.s.db.execute("DROP TRIGGER fail_operation")
        self.assertEqual(1, self.call("grant.create", **data)["epoch"])

    def test_renew_retry_scope_expiry_and_clock_rollback(self):
        data = self.payload()
        grant = self.call("grant.create", **data)
        renew = dict(operation_id=str(uuid.uuid4()), session_id=data["session_id"],
                     epoch=grant["epoch"], grant_id=grant["grant_id"], ttl_seconds=120)
        result = self.call("grant.renew", **renew)
        self.clock[0] += 20
        self.assertEqual(result, self.call("grant.renew", **renew))
        self.assert_code("OperationConflict", lambda: self.call("grant.renew", **{**renew, "ttl_seconds": 180}))
        lease = self.node(grant, "grant.lease")
        self.assertEqual(data["session_id"], lease["session_id"])
        self.assertLessEqual(lease["remaining_seconds"], 100)
        self.clock[0] -= 500
        with patch("ocean_zfs.service.time.monotonic", return_value=self.s.grant_deadlines[grant["grant_id"]]+1):
            self.assert_code("StaleGrant", lambda: self.node(grant, "grant.lease"))
        self.assert_code("StaleGrant", lambda: self.call("grant.renew", **renew))

    def test_expiry_lookup_does_not_resurrect(self):
        data = self.payload()
        self.call("grant.create", **data)
        self.clock[0] += 61
        self.assert_code("GrantUnavailable", lambda: self.call("grant.result", operation_id=data["operation_id"]))

    def test_process_death_before_and_after_commit(self):
        import subprocess
        import sys
        import textwrap
        for boundary in ("before", "after"):
            folder = self.base / boundary
            folder.mkdir()
            script = textwrap.dedent('''
                import os,sys,uuid
                from pathlib import Path
                from tests.test_storage import FakeControl
                from ocean_zfs.service import Service
                root=Path(sys.argv[1])
                s=Service(root/'db',FakeControl(root),mount_check=lambda _:True)
                s.request('ocean-backend','project.create',dict(project_id='crash',owner_id='u',quotas={'live':2**25,'total':2**26,'state':2**25}))
                actual=s.db
                class CrashDB:
                    def __getattr__(self,k): return getattr(actual,k)
                    def execute(self,sql,*args):
                        if sql=='COMMIT':
                            if sys.argv[2]=='before': os._exit(73)
                            actual.execute(sql,*args)
                            os._exit(73)
                        return actual.execute(sql,*args)
                s.db=CrashDB()
                s.request('ocean-backend','grant.create',dict(operation_id='11111111-1111-4111-8111-111111111111',project_id='crash',directory='Backend',session_id='22222222-2222-4222-8222-222222222222',node_cn='ocean-node-test',native_session_id='test',agent_type='test',harness_version='1'))
            ''')
            self.assertEqual(73, subprocess.run([sys.executable, "-c", script, str(folder), boundary], capture_output=True).returncode)
            authority = Service(folder / "db", baseline.FakeControl(folder), mount_check=lambda _: True)
            try:
                count = 1 if boundary == "after" else 0
                self.assertEqual(count, authority.db.execute("SELECT count(*) FROM grants").fetchone()[0])
                self.assertEqual(count, authority.db.execute("SELECT count(*) FROM grant_operations").fetchone()[0])
                with self.assertRaises(Exception) as failure:
                    authority.request("ocean-backend", "grant.result", {"operation_id": "11111111-1111-4111-8111-111111111111"})
                self.assertEqual("GrantUnavailable" if count else "OperationNotFound", failure.exception.code)
            finally:
                authority.close()

    def test_renew_transaction_rollback_does_not_extend_lease(self):
        data = self.payload()
        grant = self.call("grant.create", **data)
        deadline = self.s.grant_deadlines[grant["grant_id"]]
        self.s.db.execute("CREATE TRIGGER fail_renew BEFORE INSERT ON renew_operations BEGIN SELECT RAISE(ABORT,'injected'); END")
        renew = dict(operation_id=str(uuid.uuid4()), session_id=data["session_id"],
                     epoch=grant["epoch"], grant_id=grant["grant_id"], ttl_seconds=120)
        with self.assertRaises(Exception):
            self.call("grant.renew", **renew)
        self.assertFalse(self.s.db.in_transaction)
        self.assertEqual(deadline, self.s.grant_deadlines[grant["grant_id"]])
        self.assertEqual(grant["expires_at"], self.s.db.execute("SELECT expires FROM grants").fetchone()[0])
        self.s.db.execute("DROP TRIGGER fail_renew")
        self.assertGreater(self.call("grant.renew", **renew)["expires_at"], grant["expires_at"])

    def test_diagnostics_never_include_token_or_exception_text(self):
        data = self.payload()
        with self.assertLogs("ocean", level="INFO") as logs:
            grant = self.call("grant.create", **data)
        self.assertNotIn(grant["token"], " ".join(logs.output))
        for message in logs.records:
            record = json.loads(message.getMessage())
            self.assertEqual("ocean-zfs", record["service"])
            self.assertIn("duration_ms", record)
            self.assertTrue(record["timestamp"].endswith("+00:00"))
        with patch.object(self.s, "_request", side_effect=RuntimeError("private-key-sentinel")):
            with self.assertLogs("ocean", level="INFO") as logs:
                with self.assertRaises(RuntimeError):
                    self.call("ready")
        self.assertNotIn("private-key-sentinel", " ".join(logs.output))
