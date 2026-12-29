"""Live, low-rate connectivity sentinel for the running Teras network."""

from __future__ import annotations

import ipaddress
import threading
from collections import deque
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable

import docker


PREFERRED = {"csnet-PC1": "csnet-PC2", "grab-PC1": "grab-PC2", "CAM1": "DOOR1"}


@dataclass(frozen=True)
class Target:
    host: str
    peer: str
    tenant: str
    address: str


def _is_ping_blocked(intent: dict, src: str, dst: str) -> bool:
    """Return True when the intent's ACLs intentionally block ICMP ping between src and dst."""
    for acl in intent.get("teras:acls", []):
        pair_matches = (
            (acl.get("src") == src and acl.get("dst") == dst)
            or (acl.get("src") == dst and acl.get("dst") == src)
        )
        if not pair_matches:
            continue
        if acl.get("protocol", "any") not in ("any", "icmp"):
            continue
        if acl.get("src-port", "any") != "any" or acl.get("dst-port", "any") != "any":
            continue
        action = acl.get("action")
        if action == "allow":
            return False
        if action == "block":
            return True
    return False


def discover_targets(intent: dict) -> list[Target]:
    targets = []
    for tenant in intent.get("teras:tenants", []):
        hosts = {host["name"]: host for host in tenant.get("hosts", [])}
        for host, preferred in PREFERRED.items():
            if host not in hosts:
                continue
            peers = ([preferred] if preferred in hosts else []) + [
                name for name in hosts if name not in (host, preferred)
            ]
            for peer in peers:
                if _is_ping_blocked(intent, host, peer):
                    continue
                address = hosts[peer].get("ipv4_address")
                if address:
                    targets.append(Target(host, peer, tenant["name"], str(ipaddress.ip_interface(address).ip)))
                    break
    return targets


def timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class CanaryMonitor:
    def __init__(
        self, intent: Callable[[], dict], ready: Callable[[], bool],
        guard: Callable[[], object | None], alert: Callable[[dict], None],
        *, interval: float = 10, threshold: int = 2, timeout: int = 1,
        client_factory=docker.from_env, sample: Callable[[dict], None] | None = None,
    ):
        self.intent = intent
        self.ready = ready
        self.guard = guard
        self.alert = alert
        self.sample = sample
        self.interval = interval
        self.threshold = threshold
        self.timeout = timeout
        self.client_factory = client_factory
        self._client = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._paused = False
        self._thread = None
        self._targets = {}
        self._alerts = deque(maxlen=30)

    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="teras-canary", daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self.timeout * 3 + 2)
            self._thread = None
        if self._client is not None:
            self._client.close()
            self._client = None

    def status(self) -> dict:
        with self._lock:
            if not discover_targets(deepcopy(self.intent())):
                return self._snapshot("not_configured")
            states = [item["state"] for item in self._targets.values()]
            state = "degraded" if "degraded" in states else "checking" if "checking" in states else "healthy" if states else "waiting"
            return self._snapshot(state)

    def _run(self):
        while not self._stop.wait(self.interval):
            if not self._paused:
                self.check()

    def pause(self):
        with self._lock:
            self._paused = True

    def resume(self):
        with self._lock:
            self._paused = False

    def _probe(self, target: Target) -> tuple[bool, str | None]:
        if self._client is None:
            self._client = self.client_factory()
        try:
            container = self._client.containers.get(target.host)
            code, output = container.exec_run(
                ["ping", "-c", "1", "-W", str(self.timeout), target.address]
            )
            if code == 0:
                return True, None
            return False, output.decode(errors="replace").strip() or f"ping exited {code}"
        except (docker.errors.DockerException, OSError) as error:
            return False, str(error)

    def _guard_status(self) -> dict:
        guard = self.guard()
        if guard is None:
            return {}
        try:
            result = guard.status()
        except (RuntimeError, OSError, ValueError) as error:
            return {"error": str(error)}
        return result if isinstance(result, dict) else {}

    def check(self, *, immediate: bool = False) -> dict:
        with self._lock:
            if self._paused and not immediate:
                return self._snapshot("waiting")
            intent = deepcopy(self.intent())
            targets = discover_targets(intent)
            existing = {
                host["name"] for tenant in intent.get("teras:tenants", [])
                for host in tenant.get("hosts", [])
            }
            for host, previous in self._targets.items():
                if (
                    host in existing
                    and previous["peer"] in existing
                    and not _is_ping_blocked(intent, host, previous["peer"])
                ):
                    targets = [target for target in targets if target.host != host]
                    targets.append(Target(host, previous["peer"], previous["tenant"], previous["address"]))
            if not targets:
                self._targets = {}
                return self._snapshot("not_configured")
            if not self.ready():
                return self._snapshot("waiting")
            results = {}
            for target in targets:
                previous = self._targets.get(target.host, {})
                if previous.get("peer") != target.peer:
                    previous = {}
                good, error = self._probe(target)
                if not good and immediate:
                    good, error = self._probe(target)
                failures = 0 if good else previous.get("failures", 0) + 1
                state = "healthy" if good else "degraded" if immediate or failures >= self.threshold else "checking"
                if not good and state == "checking" and previous.get("state") == "degraded":
                    state = "degraded"
                result = {
                    "host": target.host, "peer": target.peer, "tenant": target.tenant,
                    "address": target.address, "state": state, "failures": failures,
                    "last_checked": timestamp(), "last_success": timestamp() if good else previous.get("last_success"),
                    "error": error,
                }
                if state == "degraded" and previous.get("state") != "degraded":
                    self._emit(result, previous)
                elif good and previous.get("state") == "degraded":
                    self._emit(result, previous)
                results[target.host] = result
            self._targets = results
            if any(not item["error"] for item in results.values()):
                state = "healthy" if all(item["state"] == "healthy" for item in results.values()) else "checking"
            else:
                state = "degraded" if all(item["state"] == "degraded" for item in results.values()) else "checking"
            if any(item["state"] == "degraded" for item in results.values()):
                state = "degraded"
            snapshot = self._snapshot(state)
            if self.sample is not None:
                self.sample(snapshot)
            return snapshot

    def _emit(self, result: dict, previous: dict):
        guard = self._guard_status() if result["state"] == "degraded" else {}
        host_guard = guard.get("hosts", {}).get(result["host"], {})
        event = {
            "kind": "canary", "time": timestamp(), "host": result["host"],
            "peer": result["peer"], "tenant": result["tenant"],
            "previous": previous.get("state"), "state": result["state"],
            "error": result["error"], "guard_blocked": host_guard.get("blocked"),
            "guard_available": host_guard.get("available"), "guard_error": guard.get("errors", {}).get(result["host"]),
        }
        self._alerts.append(event)
        self.alert(event)

    def _snapshot(self, state: str) -> dict:
        return {"state": state, "hosts": deepcopy(self._targets), "alerts": list(self._alerts)}
