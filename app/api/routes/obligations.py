from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Header, Query, Request, Response
from fastapi.responses import JSONResponse

from app.api.auth import CurrentUser
from app.api.schemas import CreateObligation, ListObligationsQuery, UpdateObligation
from app.domain import errors
from app.services import obligations

router = APIRouter(prefix="/v1/obligations", tags=["obligations"])


@router.post("", status_code=201)
async def create(body: CreateObligation, request: Request, user_id: str = CurrentUser,
                 idempotency_key: Annotated[str | None, Header()] = None):
    status, payload = await obligations.create_obligation(request.app.state.deps, user_id, body, idempotency_key)
    return JSONResponse(payload, status_code=status)


@router.get("")
async def list_(query: Annotated[ListObligationsQuery, Query()], request: Request, user_id: str = CurrentUser):
    return await obligations.list_obligations(request.app.state.deps, user_id, query)


@router.get("/{ob_id}")
async def get(ob_id: UUID, request: Request, user_id: str = CurrentUser):
    return await obligations.get_obligation(request.app.state.deps, user_id, ob_id)


@router.patch("/{ob_id}")
async def update(ob_id: UUID, body: UpdateObligation, request: Request, user_id: str = CurrentUser,
                 if_match: Annotated[str | None, Header()] = None):
    version = None
    if if_match is not None:
        try:
            version = int(if_match.strip('"W/'))
        except ValueError:
            raise errors.validation([{"path": "If-Match", "message": "must be the integer version"}])
    return await obligations.update_obligation(request.app.state.deps, user_id, ob_id, body, version)


@router.delete("/{ob_id}", status_code=204)
async def delete(ob_id: UUID, request: Request, user_id: str = CurrentUser):
    await obligations.delete_obligation(request.app.state.deps, user_id, ob_id)
    return Response(status_code=204)
