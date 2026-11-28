"""Image serving, upload, and generation routes."""

from __future__ import annotations

import base64
from typing import Any

import httpx
from fastapi import APIRouter, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy import select

from cognis.api.common import api_exception, forbid_mutation_for_viewer, require_current_user
from cognis.core.avatar_access import get_current_avatar_reference
from cognis.core.image_variants import AVATAR_DISPLAY_SIZE, downscaled_image
from cognis.core.project_access import can_read_conversation, resolve_project_role
from cognis.logging import get_logger
from cognis.store.models import (
    Agent,
    AppChannelDeliveryRow,
    ChannelAccountRow,
    ChannelDeliveryOutboxRow,
    ProjectRow,
    User,
)
from cognis.store.project_queries import user_has_any_project_agent_access
from cognis.store.queries import get_active_agent_grant, get_agent, get_conversation

logger = get_logger(__name__)

router = APIRouter(prefix="/api/v1/images", tags=["images"])
users_router = APIRouter(prefix="/api/v1/users", tags=["images"])

# Image IDs never change content, and avatars are not secret, so a client keeps
# its copy even after it loses access.
_IMAGE_CACHE = "private, max-age=31536000, immutable"
# The email address names whichever avatar the user has now; a change shows
# within five minutes, and an unchanged avatar revalidates without a body.
_USER_AVATAR_CACHE = "private, max-age=300"

_ALLOWED_CONTENT_TYPES = {"image/png", "image/jpeg", "image/webp"}
_MAX_UPLOAD_SIZE = 2 * 1024 * 1024  # 2 MB


class ImageGenerateRequest(BaseModel):
    """Request body for image generation."""

    prompt: str
    size: str = "1024x1024"
    quality: str | None = None


class AvatarPromptRequest(BaseModel):
    """Request body for avatar prompt generation."""

    name: str = ""
    description: str = ""
    personality: dict[str, Any] | None = None


@router.get("/{image_id}")
async def serve_image(
    request: Request,
    image_id: str,
    conversation_id: str | None = None,
    contact_id: str | None = None,
    size: str | None = None,
) -> Response:
    """Serve an image from the artifact store.

    Validates ownership or an explicit shared avatar entitlement.
    Returns 404 for non-existent or non-owned images (anti-enumeration).
    ``size`` asks for the avatar display copy instead of the original.
    """
    if size is not None and size != str(AVATAR_DISPLAY_SIZE):
        raise api_exception(400, "validation_error", f"size must be {AVATAR_DISPLAY_SIZE}")
    user = require_current_user(request)
    artifact_store = _get_artifact_store(request)

    # Try loading metadata to check ownership
    namespace = "avatars"
    meta = await artifact_store.async_load_metadata("avatars", image_id, "image")
    if meta is None:
        # Also check "images" namespace (tool-generated images)
        meta = await artifact_store.async_load_metadata("images", image_id, "image")
        if meta is None:
            raise api_exception(404, "not_found", "Image not found")
        namespace = "images"

    # Admin status does not grant access to another user's content.
    conversation_avatar = False
    if conversation_id and namespace == "avatars":
        async with request.app.state.session_factory() as session:
            conversation = await get_conversation(session, conversation_id)
            if conversation and await can_read_conversation(session, conversation, user.email):
                agent = await get_agent(session, conversation.agent_id)
                conversation_avatar = bool(
                    agent
                    and agent.avatar_image_id == image_id
                    and agent.owner_email == meta.owner_email
                )
    contact_avatar = False
    if contact_id and namespace == "avatars":
        async with request.app.state.session_factory() as session:
            contact_avatar = (
                await session.scalar(
                    select(AppChannelDeliveryRow.delivery_id)
                    .join(ChannelDeliveryOutboxRow)
                    .join(
                        ChannelAccountRow,
                        ChannelAccountRow.account_id == ChannelDeliveryOutboxRow.account_id,
                    )
                    .join(Agent, Agent.agent_id == ChannelAccountRow.agent_id)
                    .where(
                        AppChannelDeliveryRow.delivery_id == contact_id,
                        AppChannelDeliveryRow.recipient_email == user.email,
                        AppChannelDeliveryRow.published_at.is_not(None),
                        Agent.avatar_image_id == image_id,
                        Agent.owner_email == meta.owner_email,
                    )
                )
            ) is not None
    user_avatar = (
        namespace == "avatars"
        and bool(meta.owner_email)
        and not conversation_avatar
        and not contact_avatar
        and await _is_current_user_avatar(request, image_id, meta.owner_email)
    )
    other_users_avatar = user_avatar and meta.owner_email != user.email
    if (
        meta.owner_email
        and meta.owner_email != user.email
        and not conversation_avatar
        and not contact_avatar
        and not other_users_avatar
        and not await _can_view_shared_agent_avatar(
            request,
            image_id=image_id,
            owner_email=meta.owner_email,
            grantee_email=user.email,
            include_agent_avatars=namespace == "avatars",
        )
    ):
        raise api_exception(404, "not_found", "Image not found")

    try:
        content, content_type = await artifact_store.async_load(namespace, image_id, "image")
    except FileNotFoundError:
        raise api_exception(404, "not_found", "Image not found") from None
    if size is not None:
        content, content_type = await _avatar_display_copy(content, content_type)

    return Response(
        content=content,
        media_type=content_type,
        headers={"Cache-Control": _IMAGE_CACHE, "Content-Length": str(len(content))},
    )


async def _avatar_display_copy(content: bytes, content_type: str) -> tuple[bytes, str]:
    resized = await downscaled_image(
        content, content_type, AVATAR_DISPLAY_SIZE, AVATAR_DISPLAY_SIZE
    )
    return (resized, "image/webp") if resized is not None else (content, content_type)


async def _is_current_user_avatar(request: Request, image_id: str, owner_email: str) -> bool:
    """Active users' current avatars are visible to every signed-in user."""
    async with request.app.state.session_factory() as session:
        owner = await session.get(User, owner_email)
    return owner is not None and owner.is_active and owner.avatar_image_id == image_id


# ``path`` keeps addresses whose local part contains "/" routable.
@users_router.get("/{email:path}/avatar")
async def serve_user_avatar(request: Request, email: str) -> Response:
    """Serve an active user's current avatar to any signed-in user.

    Lets views that only know a user's email show the avatar. Users without one,
    disabled users, and unknown emails all answer 404.
    """
    require_current_user(request)
    async with request.app.state.session_factory() as session:
        owner = await session.get(User, email)
        avatar = (
            await get_current_avatar_reference(
                session, _get_artifact_store(request), owner.avatar_image_id
            )
            if owner is not None and owner.is_active and owner.avatar_image_id
            else None
        )
    # Only this user's own copy counts; never another owner's image linked by ID.
    if avatar is None or avatar.owner_email != email:
        raise api_exception(404, "not_found", "Avatar not found")
    etag = f'"{avatar.artifact_id}-{AVATAR_DISPLAY_SIZE}"'
    headers = {"Cache-Control": _USER_AVATAR_CACHE, "ETag": etag}
    if etag in request.headers.get("if-none-match", ""):
        return Response(status_code=304, headers=headers)
    try:
        content, content_type = await _get_artifact_store(request).async_load(
            "avatars", avatar.artifact_id, "image"
        )
    except FileNotFoundError:
        raise api_exception(404, "not_found", "Avatar not found") from None
    content, content_type = await _avatar_display_copy(content, content_type)
    return Response(
        content=content,
        media_type=content_type,
        headers={**headers, "Content-Length": str(len(content))},
    )


async def _can_view_shared_agent_avatar(
    request: Request,
    *,
    image_id: str,
    owner_email: str,
    grantee_email: str,
    include_agent_avatars: bool = True,
) -> bool:
    """Shared agents' avatars and avatars of projects shared with the caller."""

    async with request.app.state.session_factory() as session:
        result = await session.execute(
            select(Agent.agent_id).where(
                Agent.owner_email == owner_email,
                Agent.avatar_image_id == image_id,
            )
        )
        agent_ids = result.scalars().all() if include_agent_avatars else []
        for agent_id in agent_ids:
            grant = await get_active_agent_grant(session, str(agent_id), grantee_email)
            if grant is not None:
                return True
            if await user_has_any_project_agent_access(
                session, agent_id=str(agent_id), user_email=grantee_email
            ):
                return True
        project_result = await session.execute(
            select(ProjectRow.project_id).where(
                ProjectRow.owner_email == owner_email,
                ProjectRow.avatar_image_id == image_id,
            )
        )
        for project_id in project_result.scalars().all():
            project = await session.get(ProjectRow, project_id)
            resolution = await resolve_project_role(session, project, grantee_email)
            if resolution.role is not None:
                return True
    return False


@router.post("/upload")
async def upload_image(request: Request, file: UploadFile) -> dict[str, str]:
    """Upload an image file.

    Accepts PNG, JPEG, or WebP images up to 2MB.
    Returns the image_id and URL for use in agent avatar or other contexts.
    """
    forbid_mutation_for_viewer(request)
    user = require_current_user(request)
    artifact_store = _get_artifact_store(request)

    if file.content_type not in _ALLOWED_CONTENT_TYPES:
        raise api_exception(
            400,
            "validation_error",
            f"Unsupported image type: {file.content_type}. Allowed: PNG, JPEG, WebP.",
        )

    content = await file.read()
    if len(content) > _MAX_UPLOAD_SIZE:
        raise api_exception(
            400,
            "validation_error",
            f"Image too large ({len(content)} bytes). Maximum: {_MAX_UPLOAD_SIZE} bytes.",
        )

    image_id = artifact_store.generate_id("img")
    await artifact_store.async_save(
        "avatars",
        image_id,
        "image",
        content,
        file.content_type or "image/png",
        owner_email=user.email,
    )

    return {"image_id": image_id, "url": f"/api/v1/images/{image_id}"}


@router.post("/generate")
async def generate_image(request: Request, payload: ImageGenerateRequest) -> dict[str, Any]:
    """Generate an image from a text prompt using the configured image generation model.

    Returns the image_id and URL of the generated image.
    """
    forbid_mutation_for_viewer(request)
    user = require_current_user(request)
    artifact_store = _get_artifact_store(request)
    image_gen = _get_image_generation_provider(request)

    try:
        result = await image_gen.image_generate(
            prompt=payload.prompt,
            task_type="image_generation",
            n=1,
            size=payload.size,
            quality=payload.quality,
        )
    except Exception as exc:
        logger.warning("Image generation failed", exc_info=True)
        raise api_exception(502, "provider_error", f"Image generation failed: {exc}") from exc

    if not result.images:
        raise api_exception(502, "provider_error", "No images returned by the model")

    # Save the first generated image
    img = result.images[0]
    image_id = artifact_store.generate_id("img")
    try:
        image_bytes = await _image_bytes(img)
    except Exception:
        raise api_exception(502, "provider_error", "Invalid image data from model") from None

    await artifact_store.async_save(
        "avatars",
        image_id,
        "image",
        image_bytes,
        img.content_type,
        owner_email=user.email,
    )

    return {
        "image_id": image_id,
        "url": f"/api/v1/images/{image_id}",
        "prompt_used": img.revised_prompt or payload.prompt,
    }


@router.post("/generate-prompt")
async def generate_avatar_prompt(request: Request, payload: AvatarPromptRequest) -> dict[str, str]:
    """Generate a creative image generation prompt from agent details.

    Accepts agent name, description, personality, and purpose.
    Returns a creative prompt suitable for image generation.
    """
    forbid_mutation_for_viewer(request)
    require_current_user(request)
    llm = request.app.state.providers.llm

    personality = payload.personality or {}
    purpose = personality.get("purpose", "") if isinstance(personality, dict) else ""
    tone = personality.get("tone", "") if isinstance(personality, dict) else ""

    # Build context for prompt generation
    context_parts = [f"Agent name: {payload.name}"]
    if payload.description:
        context_parts.append(f"Description: {payload.description}")
    if purpose:
        context_parts.append(f"Purpose: {purpose}")
    if tone:
        context_parts.append(f"Tone: {tone}")
    context = "\n".join(context_parts)

    system_msg = (
        "You are a creative image prompt generator. Given details about an AI agent, "
        "generate a single creative, detailed prompt for generating a professional "
        "avatar image for this agent. The prompt should describe a visually appealing "
        "avatar that reflects the agent's personality and purpose. "
        "Output ONLY the image generation prompt, nothing else. "
        "Keep it under 200 words. Focus on visual elements: style, colors, mood, "
        "composition. Do not include text or words in the image."
    )

    try:
        response = await llm.generate(
            messages=[
                {"role": "system", "content": system_msg},
                {"role": "user", "content": context},
            ],
            task_type="default",
            temperature=1.0,
        )
        choices = response.get("choices", [])
        if choices:
            content = choices[0].get("message", {}).get("content")
            prompt = content.strip() if isinstance(content, str) else ""
            if prompt:
                return {"prompt": prompt}
    except Exception:
        logger.warning("Avatar prompt generation failed", exc_info=True)

    # Fallback: generate a simple prompt
    fallback = (
        f"A professional, modern avatar for an AI assistant named '{payload.name}'. "
        f"Clean, minimalist design with a futuristic feel. "
        f"Abstract geometric shapes or a stylized robot/AI face. "
        f"Cool blue and purple color palette. Digital art style."
    )
    return {"prompt": fallback}


def _get_artifact_store(request: Request) -> Any:
    """Get the artifact store from app state."""
    store = getattr(request.app.state, "artifact_store", None)
    if store is None:
        raise api_exception(503, "service_unavailable", "Artifact store not configured")
    return store


def _get_image_generation_provider(request: Request) -> Any:
    """Get the image generation provider from app state."""
    provider = getattr(request.app.state.providers, "image_generation", None)
    if provider is None:
        raise api_exception(
            503,
            "service_unavailable",
            "Image generation not available. Configure an image generation model in Settings.",
        )
    return provider


async def _image_bytes(img: Any) -> bytes:
    """Resolve generated image data from base64 or URL."""
    if getattr(img, "b64_json", None):
        return base64.b64decode(img.b64_json)
    image_url = getattr(img, "url", None)
    if image_url:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.get(image_url)
            response.raise_for_status()
            return response.content
    raise ValueError("Generated image does not contain base64 data or URL")
