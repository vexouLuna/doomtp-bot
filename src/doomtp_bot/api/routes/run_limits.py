"""`/api/v1/run-limits`: how much one run may do, as `!admin limit` changes it (ADR-0043)."""

from __future__ import annotations

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from doomtp_bot.api import deps
from doomtp_bot.api.access import ADMIN_READ, ADMIN_WRITE, Caller
from doomtp_bot.runtime.limits import MAX_COMMANDS, MAX_NESTING

router = APIRouter(prefix="/api/v1", tags=["data"])


class RunLimitsBody(BaseModel):
    """Only the fields sent change."""

    commands: int | None = Field(default=None, ge=1, le=MAX_COMMANDS)
    nesting: int | None = Field(default=None, ge=1, le=MAX_NESTING)


class RunLimitsOut(BaseModel):
    commands: int
    nesting: int


class RunLimitsRead(RunLimitsOut):
    max: RunLimitsOut  # what no setting may exceed


@router.get("/run-limits")
async def run_limits(request: Request, caller: Caller = ADMIN_READ) -> RunLimitsRead:
    limits = deps.run_limits(request).limits()
    return RunLimitsRead(**limits.as_dict(), max=RunLimitsOut(commands=MAX_COMMANDS, nesting=MAX_NESTING))


@router.patch("/run-limits")
async def set_run_limits(request: Request, body: RunLimitsBody, caller: Caller = ADMIN_WRITE) -> RunLimitsOut:
    limits = await deps.run_limits(request).set(
        commands=body.commands, nesting=body.nesting, actor=caller.actor.user_id, via=caller.actor.via
    )
    return RunLimitsOut(**limits.as_dict())
