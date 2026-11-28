"""Admin user management routes."""

from __future__ import annotations

from fastapi import APIRouter, Request

from cognis.api.common import api_exception, require_admin
from cognis.api.models import (
    CursorPage,
    UserCreateRequest,
    UserDataDeleteResponse,
    UserResponse,
    UserUpdateRequest,
)
from cognis.api.serializers import user_avatar_url
from cognis.core.avatar_images import AvatarImageError, snapshot_avatar_image
from cognis.core.user_deletion import UserDeletionError, delete_user_data
from cognis.mfa import revoke_user_auth_sessions
from cognis.store.queries import (
    count_admins,
    create_user,
    disable_user,
    enable_user,
    get_user,
    list_users,
    update_user,
)

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])

VALID_ROLES = {"admin", "user", "viewer", "service"}
_SYSTEM_ROLE = "system"


def _user_response(user: object) -> UserResponse:
    return UserResponse(
        email=user.email,  # type: ignore[attr-defined]
        name=user.name,  # type: ignore[attr-defined]
        role=user.role,  # type: ignore[attr-defined]
        is_active=user.is_active,  # type: ignore[attr-defined]
        created_at=user.created_at,  # type: ignore[attr-defined]
        updated_at=getattr(user, "updated_at", None),
        last_login_at=getattr(user, "last_login_at", None),
        disabled_at=getattr(user, "disabled_at", None),
        disabled_by=getattr(user, "disabled_by", None),
        avatar_image_id=getattr(user, "avatar_image_id", None),
        avatar_url=user_avatar_url(user),
    )


async def snapshot_user_avatar(request: Request, image_id: str, *, actor: str, owner: str) -> str:
    """Copy an image the actor may use into ``owner``'s avatar."""
    try:
        return await snapshot_avatar_image(
            request.app.state.session_factory,
            getattr(request.app.state, "artifact_store", None),
            image_id,
            actor=actor,
            owner=owner,
        )
    except AvatarImageError as exc:
        code = "not_found" if exc.status == 404 else "validation_error"
        raise api_exception(exc.status, code, str(exc)) from exc


@router.get("/users", response_model=CursorPage[UserResponse])
async def admin_list_users(
    request: Request,
    include_disabled: bool = False,
    limit: int = 100,
) -> CursorPage[UserResponse]:
    require_admin(request)
    async with request.app.state.session_factory() as session:
        users = await list_users(session, include_disabled=include_disabled, limit=limit)
    return CursorPage(
        items=[_user_response(u) for u in users],
        cursor=None,
        has_more=False,
    )


@router.post("/users", response_model=UserResponse, status_code=201)
async def admin_create_user(request: Request, payload: UserCreateRequest) -> UserResponse:
    admin = require_admin(request)
    if payload.role not in VALID_ROLES:
        raise api_exception(400, "validation_error", f"Invalid role: {payload.role}")

    app_state = request.app.state
    async with app_state.session_factory() as session:
        existing = await get_user(session, payload.email)
    if existing is not None:
        raise api_exception(409, "conflict", f"User {payload.email} already exists")
    avatar_image_id = (
        await snapshot_user_avatar(
            request, payload.avatar_image_id, actor=admin.email, owner=payload.email
        )
        if payload.avatar_image_id
        else None
    )
    async with app_state.session_factory() as session:
        if await get_user(session, payload.email) is not None:
            raise api_exception(409, "conflict", f"User {payload.email} already exists")
        password_hash = app_state.password_hasher.hash(payload.password)
        user = await create_user(
            session,
            email=payload.email,
            name=payload.name,
            password_hash=password_hash,
            role=payload.role,
            avatar_image_id=avatar_image_id,
        )
        await session.commit()
        await session.refresh(user)
    return _user_response(user)


@router.get("/users/{email}", response_model=UserResponse)
async def admin_get_user(request: Request, email: str) -> UserResponse:
    require_admin(request)
    async with request.app.state.session_factory() as session:
        user = await get_user(session, email)
    if user is None or user.role == _SYSTEM_ROLE:
        raise api_exception(404, "not_found", f"User {email} not found")
    return _user_response(user)


@router.patch("/users/{email}", response_model=UserResponse)
async def admin_update_user(
    request: Request, email: str, payload: UserUpdateRequest
) -> UserResponse:
    admin = require_admin(request)
    if payload.role is not None and payload.role not in VALID_ROLES:
        raise api_exception(400, "validation_error", f"Invalid role: {payload.role}")

    password_hash = None
    if payload.password is not None:
        password_hash = request.app.state.password_hasher.hash(payload.password)

    avatar_change: dict[str, str | None] = {}
    if "avatar_image_id" in payload.model_fields_set:
        async with request.app.state.session_factory() as session:
            target = await get_user(session, email)
        if target is None or target.role == _SYSTEM_ROLE:
            raise api_exception(404, "not_found", f"User {email} not found")
        avatar_change["avatar_image_id"] = (
            await snapshot_user_avatar(
                request, payload.avatar_image_id, actor=admin.email, owner=email
            )
            if payload.avatar_image_id
            else None
        )

    async with request.app.state.session_factory() as session:
        # Guard: cannot demote the last admin
        if payload.role is not None and payload.role != "admin":
            target = await get_user(session, email)
            if target is not None and target.role == "admin":
                admin_count = await count_admins(session)
                if admin_count <= 1:
                    raise api_exception(
                        400, "validation_error", "Cannot demote the last admin user"
                    )

        user = await update_user(
            session,
            email,
            name=payload.name,
            role=payload.role,
            password_hash=password_hash,
            **avatar_change,
        )
        if user is None:
            raise api_exception(404, "not_found", f"User {email} not found")
        if user.role == _SYSTEM_ROLE:
            raise api_exception(403, "forbidden", "Cannot modify system user")
        if password_hash is not None:
            await revoke_user_auth_sessions(session, user_email=email)
        await session.commit()
        await session.refresh(user)
    if password_hash is not None:
        ws_manager = getattr(request.app.state, "ws_manager", None)
        if ws_manager is not None:
            await ws_manager.disconnect_user(email)
    return _user_response(user)


@router.post("/users/{email}/disable", response_model=UserResponse)
async def admin_disable_user(request: Request, email: str) -> UserResponse:
    admin = require_admin(request)
    if admin.email == email:
        raise api_exception(400, "validation_error", "Cannot disable yourself")

    async with request.app.state.session_factory() as session:
        target = await get_user(session, email)
        if target is None or target.role == _SYSTEM_ROLE:
            raise api_exception(404, "not_found", f"User {email} not found")
        if not target.is_active:
            raise api_exception(400, "validation_error", "User is already disabled")
        # Guard: cannot disable the last admin
        if target.role == "admin":
            admin_count = await count_admins(session)
            if admin_count <= 1:
                raise api_exception(400, "validation_error", "Cannot disable the last admin user")
        user = await disable_user(session, email, disabled_by=admin.email)
        await session.commit()
        await session.refresh(user)
    ws_manager = getattr(request.app.state, "ws_manager", None)
    if ws_manager is not None:
        await ws_manager.disconnect_user(
            email,
            code=4403,
            reason="Account disabled",
        )
    return _user_response(user)


@router.post("/users/{email}/enable", response_model=UserResponse)
async def admin_enable_user(request: Request, email: str) -> UserResponse:
    require_admin(request)
    async with request.app.state.session_factory() as session:
        target = await get_user(session, email)
        if target is None or target.role == _SYSTEM_ROLE:
            raise api_exception(404, "not_found", f"User {email} not found")
        if target.is_active:
            raise api_exception(400, "validation_error", "User is already active")
        user = await enable_user(session, email)
        if user is None:
            # Its data was deleted while this request waited for the row lock.
            raise api_exception(404, "not_found", f"User {email} not found")
        await session.commit()
        await session.refresh(user)
    return _user_response(user)


@router.delete("/users/{email}", response_model=UserDataDeleteResponse)
async def admin_delete_user_data(
    request: Request, email: str, confirm: bool = False
) -> UserDataDeleteResponse:
    """Permanently delete a disabled user's data; refuse while others depend on it."""
    admin = require_admin(request)
    if admin.email == email:
        raise api_exception(400, "validation_error", "Cannot delete yourself")
    if not confirm:
        raise api_exception(
            400,
            "confirmation_required",
            "Pass ?confirm=true to permanently delete this user's data",
        )
    async with request.app.state.session_factory() as session:
        try:
            deleted = await delete_user_data(
                session,
                email,
                actor_email=admin.email,
                artifact_store=getattr(request.app.state, "artifact_store", None),
            )
        except UserDeletionError as exc:
            raise api_exception(exc.status, exc.code, exc.message, details=exc.details) from exc
        await session.commit()
    return UserDataDeleteResponse(email=email, deleted=deleted)
