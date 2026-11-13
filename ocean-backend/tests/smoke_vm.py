"""Run a new project and two test-v1 epochs through a deployed Backend."""

import argparse
import base64
import os
import time
from uuid import uuid4

import httpx2


def smoke(client, quota):
    def request(method, path, body=None):
        headers = {"Idempotency-Key": str(uuid4())} if method in {"POST", "PUT", "DELETE"} else {}
        kwargs = {"json": body} if body is not None else {}
        response = client.request(method, path, headers=headers, **kwargs)
        if response.status_code >= 400:
            raise RuntimeError(f"Backend HTTP {response.status_code}")
        if response.status_code != 202:
            return response.json()
        location = response.headers["Location"]
        if not location.startswith("/api/v1/operations/"):
            raise RuntimeError("Unexpected operation location")
        deadline = time.monotonic() + 900
        while time.monotonic() < deadline:
            status = client.get(location)
            if status.status_code != 200:
                raise RuntimeError(f"Polling HTTP {status.status_code}")
            row = status.json()
            if row["status"] == "Succeeded":
                return row["result"]
            if row["status"] in {"Failed", "RecoveryRequired"}:
                raise RuntimeError(f"Operation {row['id']} ended at {row['stage']}")
            time.sleep(1)
        raise RuntimeError("Operation polling timed out")

    project = request("POST", "/api/v1/projects", {"name": "backend-vm-" + uuid4().hex, "quota_policy": quota})
    project_id = project["project_id"]
    print("Fixture project", project_id, flush=True)
    project = f"/api/v1/projects/{project_id}"
    request("POST", project + "/directories", {"path": "test-fixture"})
    file = project + "/files/content?path=test-fixture/example.txt"
    content = base64.b64encode(b"Ocean Backend VM fixture\n").decode()
    revision = request("PUT", file, {"content": content, "expected_revision": None})["revision"]
    assert request("GET", file) == {"content": content, "revision": revision}
    started = request("POST", project + "/sessions", {"path": "test-fixture"})
    session = f"/api/v1/sessions/{started['session_id']}"
    print("Fixture session", started["session_id"], flush=True)
    assert request("POST", session + "/turns", {"text": "first VM fixture turn"})["workspace_durable"]
    saved = request("POST", session + "/save")
    assert saved["durable"] and saved["cleanup_confirmed"] and saved["fenced"]
    resumed = request("POST", session + "/resume")
    assert resumed["restored"] and resumed["epoch"] == started["epoch"] + 1
    assert resumed["session_id"] == started["session_id"]
    assert request("POST", session + "/turns", {"text": "restored VM fixture turn"})["workspace_durable"]
    final = request("POST", session + "/save")
    assert final["durable"] and final["cleanup_confirmed"] and final["fenced"]
    assert final["generation"] != saved["generation"]
    print("PASS lifecycle and restore", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", required=True)
    parser.add_argument("--quota", default="test")
    args = parser.parse_args()
    if not args.url.startswith(("https://", "http://127.0.0.1:", "http://localhost:")):
        parser.error("Use HTTPS or a local HTTP endpoint")
    try:
        with httpx2.Client(base_url=args.url, follow_redirects=False, timeout=15, trust_env=False,
                          headers={"Authorization": "Bearer " + os.environ["OCEAN_TEST_BEARER"]}) as client:
            smoke(client, args.quota)
    except (KeyError, httpx2.HTTPError, RuntimeError, AssertionError) as error:
        parser.exit(1, (str(error) if isinstance(error, RuntimeError) else "VM smoke failed") + "\n")


if __name__ == "__main__":
    main()
