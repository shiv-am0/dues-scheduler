from fastapi import APIRouter, Request

from app.api.auth import CurrentUser, issue_token
from app.api.schemas import CreateUser, UpdateUser
from app.services import users

router = APIRouter(prefix="/v1/users", tags=["users"])


@router.post("", status_code=201)
async def signup(body: CreateUser, request: Request):
    deps = request.app.state.deps
    user = await users.create_user(deps, body)
    return {"user": user, "token": issue_token(user["id"], deps.cfg.auth_secret)}


@router.get("/me")
async def me(request: Request, user_id: str = CurrentUser):
    return await users.get_user(request.app.state.deps, user_id)


@router.patch("/me")
async def update_me(body: UpdateUser, request: Request, user_id: str = CurrentUser):
    return await users.update_user(request.app.state.deps, user_id, body)
