"""HTTP API for the safe Teras network change pipeline."""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial
from typing import Any, Callable
from uuid import uuid4

import uvicorn
import yaml
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field

import telemetry
from change_pipeline import (
    ApplyResult,
    Change,
    ChangePipeline,
    ChangePlan,
    StalePlanError,
    VerificationResult,
)
from access_control import blocked_destinations
from api_auth import (
    AUDIT_SCOPE_KEY,
    Account,
    AuditLog,
    AuditMiddleware,
    AuthConfigError,
    SessionStore,
    add_audit_detail,
    check_login,
    create_token_file,
    endpoint_permissions,
    label_routes,
    load_credentials,
    load_logins,
    require_admin,
    require_read,
    validate_accounts,
)
from api_docs import swagger_page
from canary import CanaryMonitor
from network import InvalidConfigError, Network, read_config
from openflow_network import OpenFlowNetwork


class ChangeResponse(BaseModel):
    action: str
    resource: str
    before: dict[str, Any] | None
    after: dict[str, Any] | None


class PlanResponse(BaseModel):
    plan_id: str
    no_changes: bool
    changes: list[ChangeResponse]


class ApplyRequest(BaseModel):
    approved: bool


class VerificationDifferenceResponse(BaseModel):
    resource: str
    expected: dict[str, Any] | None
    actual: dict[str, Any] | None


class VerificationResponse(BaseModel):
    matches: bool
    differences: list[VerificationDifferenceResponse]


class ApplyResponse(BaseModel):
    plan_id: str
    applied: list[ChangeResponse]
    verification: VerificationResponse
    canary: dict[str, Any] | None = None


class IntentRequest(BaseModel):
    intent: dict[str, Any]


class IntentResponse(BaseModel):
    intent_id: str
    path: str
    intent: dict[str, Any]
    changed: bool = False


class ACLRequest(BaseModel):
    name: str
    src: str
    dst: str
    action: str


class ACLChangeResponse(BaseModel):
    changed: bool
    intent: IntentResponse
    plan: PlanResponse


class HostRequest(BaseModel):
    name: str = Field(min_length=2, max_length=10, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    ipv4_address: str
    ipv6_address: str
    switch: str


class HostChangeResponse(BaseModel):
    changed: bool
    intent: IntentResponse
    plan: PlanResponse


class LoginRequest(BaseModel):
    username: str
    password: str


class LoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    account: str
    role: str


class EndpointPermission(BaseModel):
    method: str
    path: str
    summary: str
    required_roles: list[str]


class WhoAmIResponse(BaseModel):
    account: str
    role: str
    allowed: list[EndpointPermission]
    denied: list[EndpointPermission]


@dataclass
class StoredPlan:
    plan: ChangePlan
    intent_id: str | None = None
    applied: bool = False


def _change_response(change: Change) -> ChangeResponse:
    return ChangeResponse(
        action=change.action,
        resource=change.resource,
        before=change.before,
        after=change.after,
    )


def _verification_response(result: VerificationResult) -> VerificationResponse:
    return VerificationResponse(
        matches=result.matches,
        differences=[
            VerificationDifferenceResponse(
                resource=difference.resource,
                expected=difference.expected,
                actual=difference.actual,
            )
            for difference in result.differences
        ],
    )


def _intent_document(intent: dict[str, Any]) -> dict[str, Any]:
    return {
        key: deepcopy(value)
        for key, value in intent.items()
        if key not in ("docker_containers", "container_names")
    }


def create_app(
    intent_file: str = "config/intent.yaml",
    path_to_venv: str = ".env",
    ipv4_underlay: bool = True,
    pipeline_factory: Callable[..., ChangePipeline] = ChangePipeline,
    network_factory: Callable[..., Network] = OpenFlowNetwork,
    intent_directory: str = "config/intents",
    token_file: str = "config/api-tokens.yaml",
    login_file: str = "config/api-accounts.yaml",
    audit_log: str = "logs/audit.log",
    accounts: dict[str, Account] | None = None,
    canary_interval: float = 10,
    canary_threshold: int = 2,
) -> FastAPI:
    audit = AuditLog(audit_log)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Fail closed before touching Docker: no credentials or no audit log, no API.
        if accounts is None:
            app.state.accounts, app.state.logins = load_credentials(
                token_file, login_file
            )
        else:
            validate_accounts(accounts)
            app.state.accounts = dict(accounts)
            app.state.logins = load_logins(login_file)
        app.state.sessions = SessionStore()
        audit.open()
        app.state.audit_log = audit
        executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="teras-network-api",
        )
        pipeline = None
        canary = None
        app.state.network_executor = executor
        try:
            loop = asyncio.get_running_loop()
            pipeline = await loop.run_in_executor(
                executor,
                partial(
                    pipeline_factory,
                    intent_file,
                    path_to_venv,
                    ipv4_underlay=ipv4_underlay,
                    network_factory=network_factory,
                ),
            )
            app.state.pipeline = pipeline
            app.state.plans = {}
            app.state.intent_versions = {
                "current": {
                    "path": intent_file,
                    "intent": _intent_document(pipeline.intent),
                }
            }
            app.state.active_intent_id = "current"
            app.state.applied_intent_id = "current"
            app.state.network_built = False
            app.state.pipeline_lock = asyncio.Lock()
            def network_ready():
                network = pipeline.network
                started = getattr(network, "_openflow_build_started", None)
                if isinstance(started, bool):
                    return started
                config = getattr(network, "config", None)
                if not isinstance(config, dict):
                    return False
                expected = {d["name"] for d in config.get("teras:underlay", {}).get("devices", [])}
                expected.update(h["name"] for t in config.get("teras:tenants", []) for h in t.get("hosts", []))
                containers = config.get("docker_containers", [])
                return bool(expected) and expected.issubset({getattr(c, "name", None) for c in containers})

            def guard():
                return getattr(pipeline.network, "flood_guard", None)

            def alert(event):
                audit.write(event)
                print(f"[CANARY] {event['host']} {event['previous']} -> {event['state']}: {event['error'] or 'recovered'}", flush=True)
                telemetry.record_canary(getattr(app.state, "telemetry_logs", None), event)

            def sample(snapshot):
                telemetry.record_canary_health(getattr(app.state, "telemetry_logs", None), snapshot)

            canary = CanaryMonitor(
                lambda: pipeline.intent, network_ready, guard, alert,
                interval=canary_interval, threshold=canary_threshold, sample=sample,
            )
            app.state.canary = canary
            canary.start()
            async with telemetry.lifespan(app):
                try:
                    yield
                finally:
                    canary.stop()
        finally:
            if canary is not None:
                canary.stop()
            if pipeline is not None:
                await asyncio.get_running_loop().run_in_executor(
                    executor,
                    pipeline.network.shutdown,
                )
            executor.shutdown(wait=True)

    async def run_network_operation(app: FastAPI, function, *args):
        return await asyncio.get_running_loop().run_in_executor(
            app.state.network_executor,
            partial(function, *args),
        )

    async def read_running_config(request: Request) -> dict[str, Any]:
        return await run_network_operation(
            request.app,
            request.app.state.pipeline.network.export_running_config,
        )

    def named_item(items: list[dict[str, Any]], name: str, label: str) -> dict:
        for item in items:
            if item.get("name") == name:
                return item
        raise HTTPException(status_code=404, detail=f"{label} not found")

    def validate_intent(intent: dict[str, Any]) -> dict[str, Any]:
        from tempfile import NamedTemporaryFile

        with NamedTemporaryFile("w", suffix=".yaml", encoding="utf-8") as stream:
            yaml.safe_dump(intent, stream, sort_keys=False)
            stream.flush()
            try:
                read_config(stream.name, path_to_venv)
            except InvalidConfigError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
        try:
            blocked_destinations(intent)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return deepcopy(intent)

    def persist_intent(intent: dict[str, Any]) -> tuple[str, str]:
        from pathlib import Path

        intent_id = str(uuid4())
        directory = Path(intent_directory)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{intent_id}.yaml"
        path.write_text(
            yaml.safe_dump(intent, sort_keys=False),
            encoding="utf-8",
        )
        return intent_id, str(path)

    async def activate_intent(request: Request, intent_id: str) -> dict[str, Any]:
        version = request.app.state.intent_versions.get(intent_id)
        if version is None:
            raise HTTPException(status_code=404, detail="Intent version not found")
        await run_network_operation(
            request.app,
            request.app.state.pipeline.replace_intent,
            deepcopy(version["intent"]),
        )
        request.app.state.active_intent_id = intent_id
        return version["intent"]

    async def create_plan_response(
        request: Request,
        intent_id: str | None,
    ) -> PlanResponse:
        if intent_id is not None:
            await activate_intent(request, intent_id)
        plan = await run_network_operation(
            request.app,
            request.app.state.pipeline.plan,
        )
        plan_id = str(uuid4())
        request.app.state.plans[plan_id] = StoredPlan(
            plan=plan, intent_id=request.app.state.active_intent_id,
        )
        return PlanResponse(
            plan_id=plan_id,
            no_changes=not plan.changes,
            changes=[_change_response(change) for change in plan.changes],
        )

    def no_change_plan(request: Request) -> PlanResponse:
        plan_id = str(uuid4())
        request.app.state.plans[plan_id] = StoredPlan(
            plan=ChangePlan(), intent_id=request.app.state.active_intent_id,
        )
        return PlanResponse(plan_id=plan_id, no_changes=True, changes=[])

    async def rollback(request: Request, previous_id: str | None):
        if previous_id is None:
            return {"attempted": False, "reason": "No distinct applied intent exists"}
        previous = request.app.state.intent_versions.get(previous_id)
        if previous is None:
            return {"attempted": False, "reason": "Previous intent is unavailable"}
        try:
            await run_network_operation(
                request.app, request.app.state.pipeline.replace_intent, deepcopy(previous["intent"]),
            )
            plan = await run_network_operation(request.app, request.app.state.pipeline.plan)
            if plan.changes:
                await run_network_operation(request.app, request.app.state.pipeline.apply, plan, True)
            verification = await run_network_operation(request.app, request.app.state.pipeline.verify)
            canary = await asyncio.to_thread(request.app.state.canary.check, immediate=True)
            if not verification.matches or canary["state"] == "degraded":
                return {"attempted": True, "succeeded": False, "verification": _verification_response(verification).model_dump(), "canary": canary}
            request.app.state.active_intent_id = previous_id
            return {"attempted": True, "succeeded": True, "intent_id": previous_id, "canary": canary}
        except (RuntimeError, StalePlanError) as exc:
            return {"attempted": True, "succeeded": False, "error": str(exc)}

    def host_address(value: str, version: int) -> str:
        try:
            address = ipaddress.ip_interface(value)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=f"Invalid IPv{version} address: {value}") from exc
        if address.version != version or "/" not in value:
            raise HTTPException(status_code=422, detail=f"Expected an IPv{version} address with prefix: {value}")
        return str(address)

    def host_link(links: list[dict[str, Any]], name: str) -> dict[str, Any] | None:
        return next((item for item in links if name in (item.get("src"), item.get("dst"))), None)

    app = FastAPI(
        title="Teras Hub Network Change API",
        description=(
            "Validate intent, preview network changes, require explicit approval, "
            "apply changes through the selected network backend, and verify runtime "
            "state."
        ),
        version="1.0.0",
        lifespan=lifespan,
        docs_url=None,
    )
    app.add_middleware(AuditMiddleware, audit_log=audit)
    read_only = [Depends(require_read)]
    admin_only = [Depends(require_admin)]
    auth_errors = {
        401: {"description": "Missing or invalid API token"},
        403: {"description": "This account's role cannot use this endpoint"},
    }

    @app.get("/docs", include_in_schema=False)
    def docs():
        return swagger_page(app.openapi_url, app.title)

    if telemetry.enabled():
        app.middleware("http")(telemetry.record_request)

    @app.get("/health", tags=["service"], summary="Check API service health")
    def health():
        return {"status": "ok"}

    @app.post(
        "/auth/login",
        response_model=LoginResponse,
        tags=["auth"],
        summary="Exchange a username and password for an API token",
        responses={401: {"description": "Wrong username or password"}},
    )
    async def login(body: LoginRequest, request: Request, response: Response):
        record = request.scope.setdefault(AUDIT_SCOPE_KEY, {})
        found = check_login(request.app.state.logins, body.username, body.password)
        if found is None:
            record.update(outcome="unauthenticated", reason="invalid login")
            raise HTTPException(status_code=401, detail="Wrong username or password")
        record.update(outcome="allowed", account=found.name, role=found.role)
        response.headers["Cache-Control"] = "no-store"
        sessions = request.app.state.sessions
        return LoginResponse(
            access_token=sessions.create(found),
            expires_in=sessions.lifetime,
            account=found.name,
            role=found.role,
        )

    @app.get(
        "/health/flood-protection",
        tags=["service"],
        summary="Read live per-host flood protection and health",
        dependencies=read_only,
        responses={**auth_errors, 503: {"description": "Flood protection is not installed or readable"}},
    )
    async def flood_health(request: Request, response: Response):
        guard = getattr(request.app.state.pipeline.network, "flood_guard", None)
        if guard is None:
            response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
            return {"installed": False, "hosts": {}, "errors": {"guard": "Flood protection is not installed"}}
        result = await run_network_operation(request.app, guard.status)
        if not result["installed"]:
            response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return result

    @app.get(
        "/health/canary",
        tags=["service"],
        summary="Read live canary health and transition alerts",
        dependencies=read_only,
        responses={**auth_errors, 503: {"description": "Live canary health is degraded"}},
    )
    async def canary_health(request: Request, response: Response):
        result = request.app.state.canary.status()
        if result["state"] == "degraded":
            response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return result

    @app.post(
        "/health/canary/check",
        tags=["service"],
        summary="Immediately run the live canary checks",
        dependencies=admin_only,
        responses={**auth_errors, 503: {"description": "Live canary health is degraded"}},
    )
    async def check_canary(request: Request, response: Response):
        result = await asyncio.to_thread(request.app.state.canary.check, immediate=True)
        if result["state"] == "degraded":
            response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return result

    @app.get(
        "/auth/whoami",
        response_model=WhoAmIResponse,
        tags=["auth"],
        summary="Show the token's account, role, and the endpoints it can use",
        responses=auth_errors,
    )
    async def whoami(request: Request, account: Account = Depends(require_read)):
        allowed, denied = endpoint_permissions(request.app, account.role)
        return WhoAmIResponse(
            account=account.name,
            role=account.role,
            allowed=allowed,
            denied=denied,
        )

    @app.get(
        "/audit",
        response_model=list[dict[str, Any]],
        tags=["auth"],
        summary="Read the newest audit log entries (admin only)",
        dependencies=admin_only,
        responses=auth_errors,
    )
    async def read_audit(
        request: Request,
        limit: int = Query(100, ge=1, le=1000),
    ):
        return await asyncio.to_thread(request.app.state.audit_log.tail, limit)

    @app.post(
        "/plans",
        response_model=PlanResponse,
        status_code=status.HTTP_201_CREATED,
        tags=["change pipeline"],
        summary="Create a plan from validated intent and observed state",
        dependencies=admin_only,
        responses=auth_errors,
    )
    async def create_plan(request: Request, intent_id: str | None = None):
        async with request.app.state.pipeline_lock:
            plan = await create_plan_response(request, intent_id)
            add_audit_detail(request, plan_id=plan.plan_id, changes=len(plan.changes))
            return plan

    @app.post(
        "/intents",
        response_model=IntentResponse,
        status_code=status.HTTP_201_CREATED,
        tags=["intent"],
        summary="Validate and save a new intent version",
        dependencies=admin_only,
        responses={
            200: {"description": "The identical intent already exists; no change"},
            **auth_errors,
        },
    )
    async def create_intent(
        payload: IntentRequest,
        request: Request,
        response: Response,
    ):
        intent = validate_intent(payload.intent)
        for intent_id, version in request.app.state.intent_versions.items():
            if version["intent"] == intent:
                add_audit_detail(request, intent_id=intent_id, changed=False)
                response.status_code = status.HTTP_200_OK
                return IntentResponse(
                    intent_id=intent_id,
                    path=version["path"],
                    intent=version["intent"],
                    changed=False,
                )
        intent_id, path = persist_intent(intent)
        request.app.state.intent_versions[intent_id] = {
            "path": path,
            "intent": intent,
        }
        add_audit_detail(request, intent_id=intent_id, changed=True)
        return IntentResponse(
            intent_id=intent_id,
            path=path,
            intent=intent,
            changed=True,
        )

    @app.get(
        "/intents",
        response_model=list[IntentResponse],
        tags=["intent"],
        summary="List saved intent versions",
        dependencies=read_only,
        responses=auth_errors,
    )
    async def list_intents(request: Request):
        return [
            IntentResponse(
                intent_id=intent_id,
                path=version["path"],
                intent=version["intent"],
            )
            for intent_id, version in request.app.state.intent_versions.items()
        ]

    @app.get(
        "/config",
        response_model=dict[str, Any],
        tags=["running config"],
        summary="Read the complete running configuration",
        dependencies=read_only,
        responses=auth_errors,
    )
    async def running_config(request: Request):
        return await read_running_config(request)

    @app.get(
        "/config/underlay",
        response_model=dict[str, Any],
        tags=["running config"],
        summary="Read underlay configuration",
        dependencies=read_only,
        responses=auth_errors,
    )
    async def underlay_config(request: Request):
        config = await read_running_config(request)
        return config.get("teras:underlay", {})

    @app.get(
        "/config/devices",
        response_model=list[dict[str, Any]],
        tags=["running config"],
        summary="List all devices",
        dependencies=read_only,
        responses=auth_errors,
    )
    async def list_devices(request: Request):
        config = await read_running_config(request)
        return config.get("teras:underlay", {}).get("devices", [])

    @app.get(
        "/config/devices/{device}",
        response_model=dict[str, Any],
        tags=["running config"],
        summary="Read one device",
        dependencies=read_only,
        responses={**auth_errors, 404: {"description": "Device not found"}},
    )
    async def get_device(device: str, request: Request):
        config = await read_running_config(request)
        return named_item(
            config.get("teras:underlay", {}).get("devices", []),
            device,
            "Device",
        )

    @app.get(
        "/config/devices/{device}/interfaces",
        response_model=list[dict[str, Any]],
        tags=["running config"],
        summary="List interfaces on one device",
        dependencies=read_only,
        responses={**auth_errors, 404: {"description": "Device not found"}},
    )
    async def get_device_interfaces(device: str, request: Request):
        config = await read_running_config(request)
        device_config = named_item(
            config.get("teras:underlay", {}).get("devices", []),
            device,
            "Device",
        )
        return device_config.get("interfaces", [])

    @app.get(
        "/config/devices/{device}/endpoints",
        response_model=list[dict[str, Any]],
        tags=["running config"],
        summary="List endpoints on one device",
        dependencies=read_only,
        responses={**auth_errors, 404: {"description": "Device not found"}},
    )
    async def get_device_endpoints(device: str, request: Request):
        return await get_device_interfaces(device, request)

    @app.get(
        "/config/tenants",
        response_model=list[dict[str, Any]],
        tags=["running config"],
        summary="List all tenants",
        dependencies=read_only,
        responses=auth_errors,
    )
    async def list_tenants(request: Request):
        config = await read_running_config(request)
        return config.get("teras:tenants", [])

    @app.get(
        "/config/tenants/{tenant}",
        response_model=dict[str, Any],
        tags=["running config"],
        summary="Read one tenant",
        dependencies=read_only,
        responses={**auth_errors, 404: {"description": "Tenant not found"}},
    )
    async def get_tenant(tenant: str, request: Request):
        config = await read_running_config(request)
        return named_item(config.get("teras:tenants", []), tenant, "Tenant")

    @app.get(
        "/config/tenants/{tenant}/hosts",
        response_model=list[dict[str, Any]],
        tags=["running config"],
        summary="List hosts in one tenant",
        dependencies=read_only,
        responses={**auth_errors, 404: {"description": "Tenant not found"}},
    )
    async def list_tenant_hosts(tenant: str, request: Request):
        config = await read_running_config(request)
        tenant_config = named_item(
            config.get("teras:tenants", []),
            tenant,
            "Tenant",
        )
        return tenant_config.get("hosts", [])

    @app.get(
        "/config/tenants/{tenant}/hosts/{host}",
        response_model=dict[str, Any],
        tags=["running config"],
        summary="Read one host in one tenant",
        dependencies=read_only,
        responses={**auth_errors, 404: {"description": "Host not found"}},
    )
    async def get_tenant_host(tenant: str, host: str, request: Request):
        config = await read_running_config(request)
        tenant_config = named_item(
            config.get("teras:tenants", []),
            tenant,
            "Tenant",
        )
        return named_item(tenant_config.get("hosts", []), host, "Host")

    @app.get(
        "/config/connections",
        response_model=dict[str, Any],
        tags=["running config"],
        summary="Read all connections",
        dependencies=read_only,
        responses=auth_errors,
    )
    async def connections_config(request: Request):
        config = await read_running_config(request)
        return config.get("teras:connections", {})

    @app.get(
        "/config/acls",
        response_model=list[dict[str, Any]],
        tags=["running config"],
        summary="List all ACLs",
        dependencies=read_only,
        responses=auth_errors,
    )
    async def acls_config(request: Request):
        config = await read_running_config(request)
        return config.get("teras:acls", [])

    @app.post(
        "/acls",
        response_model=ACLChangeResponse,
        status_code=status.HTTP_201_CREATED,
        tags=["intent"],
        summary="Add an ACL and create a plan for the resulting intent",
        dependencies=admin_only,
        responses={
            200: {"description": "The identical ACL already exists; no change"},
            409: {"description": "The ACL name exists with different details"},
            **auth_errors,
        },
    )
    async def add_acl(
        payload: ACLRequest,
        request: Request,
        response: Response,
    ):
        add_audit_detail(request, acl=payload.name, src=payload.src, dst=payload.dst)
        async with request.app.state.pipeline_lock:
            active = request.app.state.active_intent_id
            intent = deepcopy(request.app.state.intent_versions[active]["intent"])
            acls = intent.setdefault("teras:acls", [])
            existing = next(
                (acl for acl in acls if acl["name"] == payload.name),
                None,
            )
            requested = payload.model_dump()
            if existing is not None:
                if all(existing.get(key) == value for key, value in requested.items()):
                    add_audit_detail(request, changed=False)
                    response.status_code = status.HTTP_200_OK
                    return ACLChangeResponse(
                        changed=False,
                        intent=IntentResponse(
                            intent_id=active,
                            path=request.app.state.intent_versions[active]["path"],
                            intent=intent,
                        ),
                        plan=no_change_plan(request),
                    )
                raise HTTPException(
                    status_code=409,
                    detail="ACL name already exists with different details",
                )
            acls.append(payload.model_dump())
            intent = validate_intent(intent)
            intent_id, path = persist_intent(intent)
            request.app.state.intent_versions[intent_id] = {
                "path": path,
                "intent": intent,
            }
            await activate_intent(request, intent_id)
            plan = await create_plan_response(request, None)
            add_audit_detail(request, intent_id=intent_id, plan_id=plan.plan_id)
            return ACLChangeResponse(
                changed=True,
                intent=IntentResponse(
                    intent_id=intent_id,
                    path=path,
                    intent=intent,
                ),
                plan=plan,
            )

    @app.delete(
        "/acls/{name}",
        response_model=ACLChangeResponse,
        tags=["intent"],
        summary="Delete an ACL and create a plan for the resulting intent",
        dependencies=admin_only,
        responses=auth_errors,
    )
    async def delete_acl(name: str, request: Request):
        async with request.app.state.pipeline_lock:
            active = request.app.state.active_intent_id
            intent = deepcopy(request.app.state.intent_versions[active]["intent"])
            acls = intent.setdefault("teras:acls", [])
            remaining = [acl for acl in acls if acl["name"] != name]
            if len(remaining) == len(acls):
                add_audit_detail(request, changed=False)
                return ACLChangeResponse(
                    changed=False,
                    intent=IntentResponse(
                        intent_id=active,
                        path=request.app.state.intent_versions[active]["path"],
                        intent=intent,
                    ),
                    plan=no_change_plan(request),
                )
            intent["teras:acls"] = remaining
            intent = validate_intent(intent)
            intent_id, path = persist_intent(intent)
            request.app.state.intent_versions[intent_id] = {
                "path": path,
                "intent": intent,
            }
            await activate_intent(request, intent_id)
            plan = await create_plan_response(request, None)
            add_audit_detail(request, intent_id=intent_id, plan_id=plan.plan_id)
            return ACLChangeResponse(
                changed=True,
                intent=IntentResponse(
                    intent_id=intent_id,
                    path=path,
                    intent=intent,
                ),
                plan=plan,
            )

    @app.post(
        "/tenants/{tenant}/hosts",
        response_model=HostChangeResponse,
        status_code=status.HTTP_201_CREATED,
        tags=["intent"],
        summary="Create a host on a tenant and create a plan",
        dependencies=admin_only,
        responses={
            200: {"description": "The identical host already exists; no change"},
            404: {"description": "Tenant not found"},
            409: {"description": "Host name or link exists with different details"},
            422: {"description": "Invalid host, addresses or switch"},
            **auth_errors,
        },
    )
    async def create_host(tenant: str, payload: HostRequest, request: Request, response: Response):
        add_audit_detail(request, tenant=tenant, host=payload.name, switch=payload.switch)
        async with request.app.state.pipeline_lock:
            active = request.app.state.active_intent_id
            version = request.app.state.intent_versions[active]
            intent = deepcopy(version["intent"])
            tenants = intent.get("teras:tenants", [])
            tenant_config = next((item for item in tenants if item["name"] == tenant), None)
            if tenant_config is None:
                raise HTTPException(status_code=404, detail="Tenant not found")
            switches = {
                item["name"] for item in intent.get("teras:underlay", {}).get("devices", [])
            }
            if payload.switch not in switches:
                raise HTTPException(status_code=422, detail="Switch not found in the underlay")
            if payload.name in switches:
                raise HTTPException(status_code=409, detail="Host name already belongs to a switch")

            requested = {
                "name": payload.name,
                "ipv4_address": host_address(payload.ipv4_address, 4),
                "ipv6_address": host_address(payload.ipv6_address, 6),
            }
            for owner in tenants:
                for existing in owner.get("hosts", []):
                    if existing["name"] != payload.name:
                        continue
                    if owner["name"] != tenant:
                        raise HTTPException(status_code=409, detail="Host name already exists in another tenant")
                    link = host_link(intent.get("teras:connections", {}).get("host-to-switch", []), payload.name)
                    if link is None or {link.get("src"), link.get("dst")} != {payload.name, payload.switch}:
                        raise HTTPException(status_code=409, detail="Host already exists with different connection details")
                    if any(
                        existing.get(field) is None
                        or host_address(existing[field], family) != requested[field]
                        for field, family in (("ipv4_address", 4), ("ipv6_address", 6))
                    ):
                        raise HTTPException(status_code=409, detail="Host name already exists with different details")
                    add_audit_detail(request, changed=False)
                    response.status_code = status.HTTP_200_OK
                    return HostChangeResponse(
                        changed=False,
                        intent=IntentResponse(intent_id=active, path=version["path"], intent=intent),
                        plan=no_change_plan(request),
                    )

            links = intent.setdefault("teras:connections", {}).setdefault("host-to-switch", [])
            if host_link(links, payload.name) is not None:
                raise HTTPException(status_code=409, detail="Host name already has a connection")
            for field, family in (("ipv4_address", 4), ("ipv6_address", 6)):
                address = ipaddress.ip_interface(requested[field])
                if tenant_config.get(field):
                    subnet = ipaddress.ip_network(tenant_config[field], strict=False)
                    if address.ip not in subnet:
                        raise HTTPException(status_code=422, detail=f"Host {field} is outside the tenant subnet")
                if any(
                    host.get(field) and ipaddress.ip_interface(host[field]).ip == address.ip
                    for host in tenant_config.get("hosts", [])
                ):
                    raise HTTPException(status_code=422, detail=f"Host {field} is already in use in this tenant")

            tenant_config.setdefault("hosts", []).append(requested)
            links.append({"src": payload.name, "dst": payload.switch})
            intent = validate_intent(intent)
            intent_id, path = persist_intent(intent)
            request.app.state.intent_versions[intent_id] = {"path": path, "intent": intent}
            await activate_intent(request, intent_id)
            plan = await create_plan_response(request, None)
            add_audit_detail(request, changed=True, intent_id=intent_id, plan_id=plan.plan_id)
            return HostChangeResponse(
                changed=True,
                intent=IntentResponse(intent_id=intent_id, path=path, intent=intent),
                plan=plan,
            )

    @app.delete(
        "/tenants/{tenant}/hosts/{host}",
        response_model=HostChangeResponse,
        tags=["intent"],
        summary="Remove a host from a tenant and create a plan",
        dependencies=admin_only,
        responses=auth_errors,
    )
    async def delete_host(tenant: str, host: str, request: Request):
        add_audit_detail(request, tenant=tenant, host=host)
        async with request.app.state.pipeline_lock:
            active = request.app.state.active_intent_id
            version = request.app.state.intent_versions[active]
            intent = deepcopy(version["intent"])
            tenant_config = next(
                (
                    item
                    for item in intent.get("teras:tenants", [])
                    if item["name"] == tenant
                ),
                None,
            )
            if tenant_config is None:
                raise HTTPException(status_code=404, detail="Tenant not found")

            hosts = tenant_config.setdefault("hosts", [])
            if not any(item["name"] == host for item in hosts):
                add_audit_detail(request, changed=False)
                return HostChangeResponse(
                    changed=False,
                    intent=IntentResponse(
                        intent_id=active,
                        path=version["path"],
                        intent=intent,
                    ),
                    plan=no_change_plan(request),
                )

            tenant_config["hosts"] = [
                item for item in hosts if item["name"] != host
            ]
            connections = intent.setdefault("teras:connections", {})
            connections["host-to-switch"] = [
                item
                for item in connections.get("host-to-switch", [])
                if host not in (item.get("src"), item.get("dst"))
            ]
            acls = intent.get("teras:acls", [])
            remaining_acls = [
                item
                for item in acls
                if host not in (item.get("src"), item.get("dst"))
            ]
            if remaining_acls:
                intent["teras:acls"] = remaining_acls
            else:
                intent.pop("teras:acls", None)

            intent = validate_intent(intent)
            intent_id, path = persist_intent(intent)
            request.app.state.intent_versions[intent_id] = {
                "path": path,
                "intent": intent,
            }
            await activate_intent(request, intent_id)
            plan = await create_plan_response(request, None)
            add_audit_detail(
                request,
                changed=True,
                intent_id=intent_id,
                plan_id=plan.plan_id,
            )
            return HostChangeResponse(
                changed=True,
                intent=IntentResponse(
                    intent_id=intent_id,
                    path=path,
                    intent=intent,
                ),
                plan=plan,
            )

    @app.get(
        "/plans/{plan_id}",
        response_model=PlanResponse,
        tags=["change pipeline"],
        summary="Retrieve a previously generated plan",
        dependencies=read_only,
        responses={**auth_errors, 404: {"description": "Plan was not found"}},
    )
    async def get_plan(plan_id: str, request: Request):
        async with request.app.state.pipeline_lock:
            stored = request.app.state.plans.get(plan_id)
            if stored is None:
                raise HTTPException(status_code=404, detail="Plan not found")
            return PlanResponse(
                plan_id=plan_id,
                no_changes=not stored.plan.changes,
                changes=[_change_response(change) for change in stored.plan.changes],
            )

    @app.post(
        "/plans/{plan_id}/apply",
        response_model=ApplyResponse,
        tags=["change pipeline"],
        summary="Apply a plan only when explicitly approved",
        dependencies=admin_only,
        responses={
            401: {"description": "Missing or invalid API token"},
            403: {"description": "Plan was not approved, or the role cannot apply"},
            404: {"description": "Plan was not found or was already applied"},
            409: {"description": "Runtime changed after the plan was created"},
            500: {"description": "Network apply failed"},
            503: {"description": "Canary failed after apply; rollback was attempted when possible"},
        },
    )
    async def apply_plan(plan_id: str, approval: ApplyRequest, request: Request):
        async with request.app.state.pipeline_lock:
            stored = request.app.state.plans.get(plan_id)
            if stored is None or stored.applied:
                raise HTTPException(status_code=404, detail="Plan not found")
            if stored.intent_id != request.app.state.active_intent_id:
                raise HTTPException(status_code=409, detail="Active intent changed; create a new plan")
            add_audit_detail(request, approved=approval.approved)
            if not approval.approved:
                raise HTTPException(status_code=403, detail="Plan was not approved")
            before_canary = None
            previous_id = request.app.state.applied_intent_id
            if stored.plan.changes:
                before_canary = await asyncio.to_thread(request.app.state.canary.check, immediate=True)
                request.app.state.canary.pause()
            try:
                if stored.plan.changes:
                    result = await run_network_operation(
                        request.app,
                        request.app.state.pipeline.apply,
                        stored.plan,
                        True,
                    )
                else:
                    result = ApplyResult()
            except StalePlanError as exc:
                del request.app.state.plans[plan_id]
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except RuntimeError as exc:
                raise HTTPException(status_code=500, detail=str(exc)) from exc
            finally:
                if stored.plan.changes:
                    request.app.state.canary.resume()

            stored.applied = True
            request.state.applied_count = len(result.applied)
            verification = await run_network_operation(
                request.app,
                request.app.state.pipeline.verify,
            )
            request.state.matches = verification.matches
            canary = await asyncio.to_thread(request.app.state.canary.check, immediate=True) if stored.plan.changes else None
            if canary and canary["state"] == "degraded" and before_canary and before_canary["state"] == "healthy":
                rollback_result = await rollback(request, previous_id if previous_id != stored.intent_id else None)
                add_audit_detail(request, canary=canary, rollback=rollback_result)
                telemetry.record_canary_rollback(getattr(request.app.state, "telemetry_logs", None), rollback_result)
                del request.app.state.plans[plan_id]
                raise HTTPException(status_code=503, detail={"message": "Canary degraded after apply", "canary": canary, "rollback": rollback_result})
            if canary and canary["state"] == "degraded" and not request.app.state.network_built:
                await run_network_operation(request.app, request.app.state.pipeline.network.reset_runtime)
                rollback_result = {"attempted": True, "succeeded": True, "cleanup": True}
                add_audit_detail(request, canary=canary, rollback=rollback_result)
                telemetry.record_canary_rollback(getattr(request.app.state, "telemetry_logs", None), rollback_result)
                del request.app.state.plans[plan_id]
                raise HTTPException(status_code=503, detail={"message": "Initial canary failed; new network cleaned up", "canary": canary})
            if result.applied:
                request.app.state.applied_intent_id = stored.intent_id
                request.app.state.network_built = True
            add_audit_detail(
                request,
                applied=len(result.applied),
                verified=verification.matches,
                **({"canary": canary["state"]} if canary and canary["state"] not in ("not_configured", "waiting") else {}),
            )
            response = ApplyResponse(
                plan_id=plan_id,
                applied=[_change_response(change) for change in result.applied],
                verification=_verification_response(verification),
                canary=canary,
            )
            del request.app.state.plans[plan_id]
            return response

    @app.get(
        "/verification",
        response_model=VerificationResponse,
        tags=["change pipeline"],
        summary="Compare current runtime state with intent",
        dependencies=read_only,
        responses=auth_errors,
    )
    async def verify(request: Request):
        async with request.app.state.pipeline_lock:
            result = await run_network_operation(
                request.app,
                request.app.state.pipeline.verify,
            )
            request.state.matches = result.matches
            return _verification_response(result)

    label_routes(app)
    return app


app = create_app()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run the Teras Hub change API")
    parser.add_argument("--intent-file", default="config/intent.yaml")
    parser.add_argument("--venv", default=".env")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--underlay", choices=("ipv4", "ipv6"), default="ipv4")
    parser.add_argument(
        "--network-mode",
        choices=("openflow", "static"),
        default="openflow",
    )
    parser.add_argument(
        "--token-file",
        default="config/api-tokens.yaml",
        help="YAML file with the SHA-256 hashes of the admin and reader tokens",
    )
    parser.add_argument(
        "--login-file",
        default="config/api-accounts.yaml",
        help="YAML file with the usernames and passwords for POST /auth/login",
    )
    parser.add_argument(
        "--audit-log",
        default="logs/audit.log",
        help="JSON Lines file that records every API request",
    )
    parser.add_argument("--intent-directory", default="config/intents")
    parser.add_argument("--canary-interval", type=float, default=10)
    parser.add_argument("--canary-threshold", type=int, default=2)
    parser.add_argument(
        "--create-tokens",
        action="store_true",
        help="Create new admin and reader tokens, print them once, and exit",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="With --create-tokens, replace an existing token file",
    )
    args = parser.parse_args()
    if args.create_tokens:
        try:
            tokens = create_token_file(args.token_file, force=args.force)
        except AuthConfigError as exc:
            raise SystemExit(f"[!] {exc}")
        print(f"[+] Wrote token hashes to {args.token_file}")
        print("[!] Copy these tokens now; they are not stored and cannot be shown again.")
        for name, token in tokens.items():
            print(f"    {name}: {token}")
        raise SystemExit(0)
    try:
        load_credentials(args.token_file, args.login_file)
    except AuthConfigError as exc:
        raise SystemExit(f"[!] {exc}")
    uvicorn.run(
        create_app(
            args.intent_file,
            args.venv,
            ipv4_underlay=args.underlay == "ipv4",
            network_factory=OpenFlowNetwork if args.network_mode == "openflow" else Network,
            token_file=args.token_file,
            login_file=args.login_file,
            audit_log=args.audit_log,
            intent_directory=args.intent_directory,
            canary_interval=args.canary_interval,
            canary_threshold=args.canary_threshold,
        ),
        host=args.host,
        port=args.port,
    )
