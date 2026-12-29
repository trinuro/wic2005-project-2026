"""Optional JSONL telemetry for the Teras API and its managed OpenFlow network."""

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from time import monotonic

from docker.errors import DockerException, NotFound

from monitoring import OpenFlowMonitor, SAMPLE_SECONDS

logger = logging.getLogger(__name__)


def enabled():
    return bool(os.getenv("TERAS_LOG_DIR"))


def record_canary(logs, event):
    if logs is None:
        return
    fields = {key: value for key, value in event.items() if key not in ("kind", "time")}
    fields["value"] = {"healthy": 1, "degraded": 0}.get(event.get("state"), -1)
    logs.write("events", "canary", **fields)


def record_canary_health(logs, snapshot):
    if logs is None:
        return
    for host in snapshot.get("hosts", {}).values():
        fields = {key: host.get(key) for key in ("host", "peer", "tenant", "state", "failures", "last_success")}
        fields["value"] = {"healthy": 1, "degraded": 0, "checking": -1}.get(host.get("state"), -2)
        logs.write("network", "canary_health", **fields)


def record_canary_rollback(logs, result):
    if logs is None:
        return
    fields = {key: result.get(key) for key in ("attempted", "succeeded", "cleanup", "reason", "error")}
    fields["value"] = 1 if result.get("succeeded") else 0 if result.get("attempted") else -1
    logs.write("events", "canary_rollback", **fields)


class Logs:
    def __init__(self, directory):
        path = Path(directory)
        path.mkdir(parents=True, exist_ok=True)
        self.writers = {}
        for name in ("network", "api", "events"):
            writer = logging.Logger(name)
            writer.addHandler(RotatingFileHandler(
                path / f"{name}.log", maxBytes=10 * 1024**2, backupCount=3,
                encoding="utf-8", delay=True,
            ))
            self.writers[name] = writer

    def write(self, stream, kind, **fields):
        row = {"timestamp": datetime.now(timezone.utc).isoformat(), "kind": kind, **fields}
        self.writers[stream].info(json.dumps(row, separators=(",", ":")))

    def close(self):
        for writer in self.writers.values():
            for handler in writer.handlers:
                handler.close()


async def record_request(request, call_next):
    logs = request.app.state.telemetry_logs
    if logs is None:
        return await call_next(request)
    started = monotonic()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    finally:
        # Route templates exclude user-supplied paths, UUIDs, bodies and query strings.
        route = getattr(request.scope.get("route"), "path", "unmatched")
        fields = {"route": route, "method": request.method, "status": status,
                  "error": int(status >= 400), "duration_ms": round((monotonic() - started) * 1000, 2)}
        if hasattr(request.state, "matches"):
            fields["matches"] = request.state.matches
        if route == "/plans/{plan_id}/apply":
            if hasattr(request.state, "applied_count"):
                fields["applied_count"] = request.state.applied_count
                if status >= 400:
                    fields["outcome"] = "verification_error"
                else:
                    fields["outcome"] = "verified" if request.state.matches else "drift"
            else:
                fields["outcome"] = "rejected" if status < 500 else "failed"
        logs.write("api", "request", **fields)


def switch_failure(container):
    try:
        container.reload()
        return "UNREACHABLE" if container.status == "running" else "OFFLINE"
    except NotFound:
        return "OFFLINE"
    except (DockerException, OSError):
        return "UNKNOWN"


class NetworkTelemetry:
    def __init__(self, logs, auto_repair=False):
        self.logs = logs
        self.auto_repair = auto_repair
        self.containers = None
        self.monitor = None
        self.previous = {}

    def collect(self, network):
        config = network.config
        containers = config.get("docker_containers")
        devices = config["teras:underlay"]["devices"]
        if not containers or not any(d.get("dpid") for d in devices):
            self.monitor = self.containers = None
            self.previous.clear()
            self.logs.write("network", "summary", online=0, active=0, failed=0, unknown=0)
            return

        # Rebuilds replace the list. Never carry counters or repair authority to new ports.
        if self.containers is not containers:
            self.monitor = OpenFlowMonitor(network)
            self.containers = containers
            self.previous.clear()

        now = monotonic()
        samples = self.monitor.sample(auto_repair=self.auto_repair, tolerate_missing=True)
        readings = {(s["switch"], s.get("interface")): s for s in samples}
        current = {}
        online = active = failed = unknown = 0
        for switch, (container, _, ports) in self.monitor.switches.items():
            failure = readings.get((switch, None))
            state = "ONLINE"
            if failure:
                state = "OFFLINE" if failure.get("offline") else switch_failure(container)
            online += state == "ONLINE"
            self.logs.write("network", "switch", switch=switch, state=state,
                            value={"ONLINE": 1, "OFFLINE": 0, "UNREACHABLE": -1, "UNKNOWN": -2}[state])
            self.transition(current, switch, None, state, now, {})
            for interface in ports:
                sample = readings.get((switch, interface), {})
                state = sample.get("state", "UNKNOWN")
                active += state == "UP"
                failed += state in ("DOWN", "LINK_DOWN")
                unknown += state == "UNKNOWN"
                previous = self.transition(current, switch, interface, state, now, sample)
                fields = self.counters(sample, now, previous)
                self.logs.write("network", "port", switch=switch, interface=interface,
                                state=state, value={"UP": 1, "DOWN": 0, "LINK_DOWN": -1, "UNKNOWN": -2}[state],
                                attempts=sample.get("repair_attempts", 0), **fields)
        self.previous = current
        self.logs.write("network", "summary", online=online, active=active, failed=failed, unknown=unknown)

    def transition(self, current, switch, interface, state, now, sample):
        key = switch, interface
        current[key] = (state, now, sample)
        observation = self.previous.get(key, (None, now, {}))
        previous, _, last = observation
        if state != previous and (previous or state not in ("UP", "ONLINE")):
            self.logs.write("events", "change", switch=switch, interface=interface,
                            previous=previous, state=state)
        repair = sample.get("repair")
        if (sample.get("error") and "repair_attempts" in last
                and sample["repair_attempts"] > last["repair_attempts"]):
            repair = "failed"
        if repair and repair != last.get("repair"):
            self.logs.write("events", "repair", switch=switch, interface=interface,
                            result=repair, attempts=sample["repair_attempts"])
        return observation

    @staticmethod
    def counters(sample, now, observation):
        _, then, last = observation
        fields = {}
        for direction in ("rx", "tx"):
            counter = direction + "_packets"
            value, old = sample.get(counter), last.get(counter)
            if value is not None:
                fields[counter] = value
                if old is not None and value >= old and now > then:
                    fields[direction + "_pps"] = round((value - old) / (now - then), 3)
        return fields


async def poll(app, collector, interval, stop):
    state = app.state
    while not stop.is_set():
        try:
            # Serialize with plan/apply/verify on the pipeline's existing worker.
            async with state.pipeline_lock:
                if stop.is_set():
                    break
                await asyncio.get_running_loop().run_in_executor(
                    state.network_executor, collector.collect, state.pipeline.network
                )
        except Exception:
            logger.exception("Network telemetry sample failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except TimeoutError:
            pass


@asynccontextmanager
async def lifespan(app):
    app.state.telemetry_logs = None
    if not enabled():
        yield
        return
    auto_repair = os.getenv("TERAS_AUTO_REPAIR", "").lower() == "true"
    try:
        interval = SAMPLE_SECONDS if auto_repair else int(os.getenv("TERAS_SAMPLE_SECONDS", "5"))
        if not 1 <= interval <= 30:
            raise ValueError("TERAS_SAMPLE_SECONDS must be between 1 and 30")
        logs = Logs(os.environ["TERAS_LOG_DIR"])
    except (OSError, ValueError):
        logger.exception("Telemetry disabled")
        yield
        return

    app.state.telemetry_logs = logs
    stop = asyncio.Event()
    task = asyncio.create_task(poll(app, NetworkTelemetry(logs, auto_repair), interval, stop))
    try:
        yield
    finally:
        stop.set()
        await task
        logs.close()
