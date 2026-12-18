"""HTTP API for the safe Teras network change pipeline."""

from __future__ import annotations

import argparse
import asyncio
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial
from typing import Any, Callable
from uuid import uuid4

import uvicorn
import yaml
from fastapi import FastAPI, HTTPException, Request, status
from pydantic import BaseModel

import telemetry
from change_pipeline import (
    Change,
    ChangePipeline,
    ChangePlan,
    StalePlanError,
    VerificationResult,
)
from access_control import blocked_destinations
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


class IntentRequest(BaseModel):
    intent: dict[str, Any]


class IntentResponse(BaseModel):
    intent_id: str
    path: str
    intent: dict[str, Any]


class ACLRequest(BaseModel):
    name: str
    src: str
    dst: str
    action: str


class ACLChangeResponse(BaseModel):
    intent: IntentResponse
    plan: PlanResponse


@dataclass
class StoredPlan:
    plan: ChangePlan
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
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="teras-network-api",
        )
        pipeline = None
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
            app.state.pipeline_lock = asyncio.Lock()
            async with telemetry.lifespan(app):
                yield
        finally:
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
        request.app.state.plans[plan_id] = StoredPlan(plan=plan)
        return PlanResponse(
            plan_id=plan_id,
            no_changes=not plan.changes,
            changes=[_change_response(change) for change in plan.changes],
        )

    app = FastAPI(
        title="Teras Hub Network Change API",
        description=(
            "Validate intent, preview network changes, require explicit approval, "
            "apply changes through the selected network backend, and verify runtime "
            "state."
        ),
        version="1.0.0",
        lifespan=lifespan,
    )

    if telemetry.enabled():
        app.middleware("http")(telemetry.record_request)

    @app.get("/health", tags=["service"], summary="Check API service health")
    def health():
        return {"status": "ok"}

    @app.post(
        "/plans",
        response_model=PlanResponse,
        status_code=status.HTTP_201_CREATED,
        tags=["change pipeline"],
        summary="Create a plan from validated intent and observed state",
    )
    async def create_plan(request: Request, intent_id: str | None = None):
        async with request.app.state.pipeline_lock:
            return await create_plan_response(request, intent_id)

    @app.post(
        "/intents",
        response_model=IntentResponse,
        status_code=status.HTTP_201_CREATED,
        tags=["intent"],
        summary="Validate and save a new intent version",
    )
    async def create_intent(payload: IntentRequest, request: Request):
        intent = validate_intent(payload.intent)
        intent_id, path = persist_intent(intent)
        request.app.state.intent_versions[intent_id] = {
            "path": path,
            "intent": intent,
        }
        return IntentResponse(intent_id=intent_id, path=path, intent=intent)

    @app.get(
        "/intents",
        response_model=list[IntentResponse],
        tags=["intent"],
        summary="List saved intent versions",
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

    @app.post(
        "/acls",
        response_model=ACLChangeResponse,
        status_code=status.HTTP_201_CREATED,
        tags=["intent"],
        summary="Add an ACL and create a plan for the resulting intent",
    )
    async def add_acl(payload: ACLRequest, request: Request):
        async with request.app.state.pipeline_lock:
            active = request.app.state.active_intent_id
            intent = deepcopy(request.app.state.intent_versions[active]["intent"])
            acls = intent.setdefault("teras:acls", [])
            if any(acl["name"] == payload.name for acl in acls):
                raise HTTPException(status_code=409, detail="ACL name already exists")
            acls.append(payload.model_dump())
            intent = validate_intent(intent)
            intent_id, path = persist_intent(intent)
            request.app.state.intent_versions[intent_id] = {
                "path": path,
                "intent": intent,
            }
            await activate_intent(request, intent_id)
            plan = await create_plan_response(request, None)
            return ACLChangeResponse(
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
    )
    async def delete_acl(name: str, request: Request):
        async with request.app.state.pipeline_lock:
            active = request.app.state.active_intent_id
            intent = deepcopy(request.app.state.intent_versions[active]["intent"])
            acls = intent.setdefault("teras:acls", [])
            remaining = [acl for acl in acls if acl["name"] != name]
            if len(remaining) == len(acls):
                raise HTTPException(status_code=404, detail="ACL not found")
            intent["teras:acls"] = remaining
            intent = validate_intent(intent)
            intent_id, path = persist_intent(intent)
            request.app.state.intent_versions[intent_id] = {
                "path": path,
                "intent": intent,
            }
            await activate_intent(request, intent_id)
            plan = await create_plan_response(request, None)
            return ACLChangeResponse(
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
        responses={404: {"description": "Plan was not found"}},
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
        responses={
            403: {"description": "Plan was not approved"},
            404: {"description": "Plan was not found or was already applied"},
            409: {"description": "Runtime changed after the plan was created"},
        },
    )
    async def apply_plan(plan_id: str, approval: ApplyRequest, request: Request):
        async with request.app.state.pipeline_lock:
            stored = request.app.state.plans.get(plan_id)
            if stored is None or stored.applied:
                raise HTTPException(status_code=404, detail="Plan not found")
            if not approval.approved:
                raise HTTPException(status_code=403, detail="Plan was not approved")
            try:
                result = await run_network_operation(
                    request.app,
                    request.app.state.pipeline.apply,
                    stored.plan,
                    True,
                )
            except StalePlanError as exc:
                del request.app.state.plans[plan_id]
                raise HTTPException(status_code=409, detail=str(exc)) from exc

            stored.applied = True
            request.state.applied_count = len(result.applied)
            verification = await run_network_operation(
                request.app,
                request.app.state.pipeline.verify,
            )
            request.state.matches = verification.matches
            response = ApplyResponse(
                plan_id=plan_id,
                applied=[_change_response(change) for change in result.applied],
                verification=_verification_response(verification),
            )
            del request.app.state.plans[plan_id]
            return response

    @app.get(
        "/verification",
        response_model=VerificationResponse,
        tags=["change pipeline"],
        summary="Compare current runtime state with intent",
    )
    async def verify(request: Request):
        async with request.app.state.pipeline_lock:
            result = await run_network_operation(
                request.app,
                request.app.state.pipeline.verify,
            )
            request.state.matches = result.matches
            return _verification_response(result)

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
    args = parser.parse_args()
    uvicorn.run(
        create_app(
            args.intent_file,
            args.venv,
            ipv4_underlay=args.underlay == "ipv4",
            network_factory=OpenFlowNetwork if args.network_mode == "openflow" else Network,
        ),
        host=args.host,
        port=args.port,
    )
