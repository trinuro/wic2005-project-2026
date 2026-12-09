"""HTTP API for the safe Teras network change pipeline."""

from __future__ import annotations

import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial
from typing import Any, Callable
from uuid import uuid4

import uvicorn
from fastapi import FastAPI, HTTPException, Request, status
from pydantic import BaseModel

from change_pipeline import (
    Change,
    ChangePipeline,
    ChangePlan,
    StalePlanError,
    VerificationResult,
)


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


def create_app(
    intent_file: str = "config/intent.yaml",
    path_to_venv: str = ".env",
    ipv4_underlay: bool = True,
    pipeline_factory: Callable[..., ChangePipeline] = ChangePipeline,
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
                ),
            )
            app.state.pipeline = pipeline
            app.state.plans = {}
            app.state.pipeline_lock = asyncio.Lock()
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

    app = FastAPI(
        title="Teras Hub Network Change API",
        description=(
            "Validate intent, preview network changes, require explicit approval, "
            "apply changes through Docker and pyroute2, and verify runtime state."
        ),
        version="1.0.0",
        lifespan=lifespan,
    )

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
    async def create_plan(request: Request):
        async with request.app.state.pipeline_lock:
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
            verification = await run_network_operation(
                request.app,
                request.app.state.pipeline.verify,
            )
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
    args = parser.parse_args()
    uvicorn.run(
        create_app(
            args.intent_file,
            args.venv,
            ipv4_underlay=args.underlay == "ipv4",
        ),
        host=args.host,
        port=args.port,
    )
