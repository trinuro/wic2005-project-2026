"""Exercise the live canary on an already-running project API; never builds a lab."""

import json
import os
import subprocess
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import docker

from canary_transfer import transfer


BASE = os.getenv("TERAS_CANARY_URL", "http://127.0.0.1:8000")
TOKEN = os.environ["TERAS_CANARY_TOKEN"]


def request(path, method="GET", data=None, expected=200):
    payload = json.dumps(data).encode() if data is not None else None
    req = Request(BASE + path, data=payload, method=method, headers={
        "Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json",
    })
    try:
        with urlopen(req, timeout=180) as response:
            status, result = response.status, json.load(response)
    except HTTPError as error:
        status, result = error.code, json.loads(error.read())
    if status not in (expected if isinstance(expected, tuple) else (expected,)):
        raise RuntimeError(f"{method} {path}: expected {expected}, got {status}: {result}")
    return result


def apply(plan):
    return request(f"/plans/{plan['plan_id']}/apply", "POST", {"approved": True})


def wait_for(predicate, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.3)
    raise RuntimeError("Timed out waiting for live canary state")


def main():
    client = docker.from_env()
    try:
        assert request("/health")["status"] == "ok"
        initial = request("/health/canary")
        assert initial["state"] == "waiting", initial
        plan = request("/plans", "POST", expected=201)
        assert not plan["no_changes"]
        result = apply(plan)
        assert result["verification"]["matches"] and result["canary"]["state"] == "healthy", result
        print("LIVE INITIAL BUILD: healthy", flush=True)

        versions = request("/intents")
        original = versions[0]["intent"]
        scaled = {**original, "teras:flood-protection": {
            "packets-per-second": 5, "burst": 3, "sustained-seconds": 2, "block-seconds": 5,
        }}
        version = request("/intents", "POST", {"intent": scaled}, expected=201)
        plan = request(f"/plans?intent_id={version['intent_id']}", "POST", expected=201)
        assert [item["resource"] for item in plan["changes"]] == ["flood-protection:current"]
        assert apply(plan)["verification"]["matches"]
        print("LIVE GUARD UPDATE: approved without rebuild", flush=True)

        transferred = transfer(client, "csnet-PC1", "csnet-PC2", "10.16.0.2")
        assert transferred["chunks"] == 16 and transferred["bytes"] == 512
        print(f"LIVE IMPORT COMPLETE: {transferred}", flush=True)

        process = subprocess.Popen([
            "docker", "exec", "csnet-PC1", "ping", "-c", "80", "-i", "0.05", "-W", "2", "10.16.0.2",
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        wait_for(lambda: request("/health/canary", expected=(200, 503))["state"] == "degraded")
        process.communicate(timeout=10)
        wait_for(lambda: request("/health/canary", expected=(200, 503))["state"] == "healthy")
        print("LIVE SUSTAINED FLOOD: csnet-PC1 degraded then recovered", flush=True)

        acl = {"name": "canary-fault", "src": "csnet-PC1", "dst": "csnet-PC2", "action": "block"}
        change = request("/acls", "POST", acl, expected=201)
        failed = request(f"/plans/{change['plan']['plan_id']}/apply", "POST", {"approved": True}, expected=503)
        assert failed["detail"]["rollback"]["succeeded"], failed
        assert not any(item["name"] == "canary-fault" for item in request("/config/acls"))
        assert request("/health/canary")["state"] == "healthy"
        print("LIVE APPROVED CHANGE: canary failure triggered rollback", flush=True)

        version = request("/intents", "POST", {"intent": original})
        plan = request(f"/plans?intent_id={version['intent_id']}", "POST", expected=201)
        if not plan["no_changes"]:
            assert apply(plan)["verification"]["matches"]
        assert request("/plans", "POST", expected=201)["no_changes"]
        print("LIVE FINAL: original intent restored; repeat plan empty", flush=True)
    finally:
        client.close()


if __name__ == "__main__":
    main()
