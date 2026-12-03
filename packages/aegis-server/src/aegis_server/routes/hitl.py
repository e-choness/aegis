"""HITL (human-in-the-loop) endpoints (PROJECT_SPEC D11/D14).

GET  /v1/runs/{run_id}         — fetch run status
POST /v1/runs/{run_id}/resume  — approve or deny a paused run
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from aegis_core.pipeline.executor import PipelineExecutor
from aegis_server.auth.protocol import Principal
from aegis_server.recording import record_run
from aegis_server.store.run_store import RunStore

router = APIRouter()


class ResumeRequest(BaseModel):
    # Anything else is rejected (422): the graph treats every decision but
    # "denied" as an approval, so a typo like "deny" must never get through.
    decision: Literal["approved", "denied"]


class RunStatusResponse(BaseModel):
    run_id: str
    route: str
    principal_id: str
    status: str
    approvers: list[str]
    events: list[dict[str, Any]] = []
    config_digest: str | None = None


class ResumeResponse(BaseModel):
    run_id: str
    status: str
    response: str | None
    events: list[dict[str, Any]]


@router.get("/v1/runs/{run_id}", response_model=RunStatusResponse)
async def get_run(run_id: str, request: Request) -> RunStatusResponse:
    run_store: RunStore = request.app.state.run_store  # type: ignore[attr-defined]
    record = await run_store.get(run_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found.")
    return RunStatusResponse(
        run_id=record.run_id,
        route=record.route,
        principal_id=record.principal_id,
        status=record.status,
        approvers=record.approvers,
        events=record.events,
        config_digest=record.config_digest,
    )


@router.post("/v1/runs/{run_id}/resume", response_model=ResumeResponse)
async def resume_run(run_id: str, body: ResumeRequest, request: Request) -> ResumeResponse:
    run_store: RunStore = request.app.state.run_store  # type: ignore[attr-defined]
    executor: PipelineExecutor = request.app.state.executor  # type: ignore[attr-defined]
    principal: Principal = request.state.principal  # type: ignore[attr-defined]

    record = await run_store.get(run_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found.")

    if record.status != "paused":
        raise HTTPException(
            status_code=409, detail=f"Run '{run_id}' is not paused (status: {record.status})."
        )

    # Authorisation: non-empty approvers list restricts who may approve/deny.
    if record.approvers and principal.id not in record.approvers:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "AEG-AUTH-003",
                "detail": (
                    f"AEG-AUTH-003: unauthorized approval — principal '{principal.id}'"
                    f" is not an approver for run '{run_id}'."
                ),
            },
        )

    decision: dict[str, object] = {"decision": body.decision}
    try:
        result = await executor.resume(run_id, record.route, decision)
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    events_dicts = [e.to_dict() for e in result.events]
    await record_run(
        run_store=run_store,
        ledger_store=getattr(request.app.state, "ledger_store", None),
        run_id=run_id,
        route=record.route,
        principal_id=record.principal_id,
        created_at=record.created_at,
        config_digest=record.config_digest,
        status=result.status,
        events=events_dicts,
        approver={
            "principal_id": principal.id,
            "decision": body.decision,
            "at": datetime.now(tz=UTC).isoformat(),
        },
    )

    return ResumeResponse(
        run_id=result.run_id,
        status=result.status,
        response=result.response,
        events=events_dicts,
    )
