from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Body, Query, Request

from app.api.auth import CurrentUser
from app.api.schemas import ListOccurrencesQuery, MarkPaid, Snooze
from app.services import occurrences

router = APIRouter(tags=["occurrences"])


@router.get("/v1/occurrences")
async def list_(query: Annotated[ListOccurrencesQuery, Query()], request: Request, user_id: str = CurrentUser):
    return await occurrences.list_occurrences(request.app.state.deps, user_id, query)


@router.post("/v1/occurrences/{occ_id}/mark-paid")
async def mark_paid(occ_id: UUID, request: Request, body: Annotated[MarkPaid, Body()] = MarkPaid(),
                    user_id: str = CurrentUser):
    return await occurrences.mark_paid(request.app.state.deps, user_id, occ_id, body)


@router.post("/v1/occurrences/{occ_id}/skip")
async def skip(occ_id: UUID, request: Request, user_id: str = CurrentUser):
    return await occurrences.skip_occurrence(request.app.state.deps, user_id, occ_id)


@router.post("/v1/occurrences/{occ_id}/snooze")
async def snooze(occ_id: UUID, request: Request, body: Annotated[Snooze, Body()] = Snooze(),
                 user_id: str = CurrentUser):
    return await occurrences.snooze_occurrence(request.app.state.deps, user_id, occ_id, body)


@router.get("/v1/notifications")
async def notifications(request: Request, user_id: str = CurrentUser,
                        status: Literal["sent", "scheduled"] = "sent",
                        limit: Annotated[int, Query(ge=1, le=100)] = 50):
    return await occurrences.list_notifications(request.app.state.deps, user_id, status, limit)
