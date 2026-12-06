"""Named inference route operations shared by HTTP and controller tools."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError

from cognis.api.common import api_exception
from cognis.core.management_access import ManagementActor
from cognis.ownership import SYSTEM_USER_EMAIL
from cognis.providers.llm.recovery_policy import NamedRouteConfig
from cognis.providers.llm.route_store import InferenceRouteStore, NamedRoute
from cognis.store.models import InferenceRoute, LLMProvider

RouteScope = Literal["global", "user"]


class RouteCreate(NamedRouteConfig):
    """Route definition plus its requested visibility; omission derives it."""

    owner_scope: RouteScope | None = None

    def route_config(self) -> NamedRouteConfig:
        return NamedRouteConfig.model_validate(self.model_dump(exclude={"owner_scope"}))


class RouteUpdate(BaseModel):
    config: NamedRouteConfig
    expected_revision: int = Field(ge=1)
    owner_scope: RouteScope | None = None


def result(route: NamedRoute) -> dict[str, Any]:
    return {
        "route_id": route.route_id,
        "revision": route.revision,
        "reference": f"cognis/{route.config.name}",
        "owner_scope": "global" if route.owner == SYSTEM_USER_EMAIL else "user",
        "config": route.config.model_dump(),
    }


async def _target_owners(
    session_factory: Any,
    actor: ManagementActor,
    config: NamedRouteConfig,
    owner: str,
    retained: set[tuple[str, str]],
) -> dict[str, str]:
    """Authorize every target provider and return its owner.

    Global routes may mix shared and private providers: each user is served
    only by the targets they can use. ``retained`` holds the exact
    ``(provider_id, model)`` targets already on the route, so other
    administrators may keep or reprioritize another user's private target but
    never add a model on that user's provider.
    """
    allowed = {SYSTEM_USER_EMAIL, actor.email if owner == SYSTEM_USER_EMAIL else owner}
    owners: dict[str, str] = {}
    async with session_factory() as session:
        for target in config.targets:
            provider = await session.get(LLMProvider, target.provider_id)
            if provider is None or (
                provider.owner_email not in allowed
                and not (
                    owner == SYSTEM_USER_EMAIL and (target.provider_id, target.model) in retained
                )
            ):
                raise ValueError("Unknown or unavailable inference provider")
            owners[target.provider_id] = provider.owner_email
    if owner == SYSTEM_USER_EMAIL and SYSTEM_USER_EMAIL not in owners.values():
        raise ValueError("A global route needs at least one shared provider target")
    return owners


async def validate_targets(llm: Any, config: NamedRouteConfig, owners: dict[str, str]) -> None:
    modes = set()
    for target in config.targets:
        # A target is valid for the user who can use its provider.
        owner = owners[target.provider_id]
        await llm.resolve_model_reference(target.reference, acting_user_email=owner)
        info = await llm.get_model_info(
            target.model,
            provider_id=target.provider_id,
            acting_user_email=owner,
        )
        modes.add((info.supports_embedding, getattr(info, "model_mode", None)))
    if len(modes) != 1:
        raise ValueError("All route targets must support the same operation")
    if any(embedding for embedding, _ in modes) and len(config.targets) != 1:
        raise ValueError("Embedding routes support exactly one target")


async def list_routes(session_factory: Any, actor: ManagementActor) -> dict[str, Any]:
    """List routes visible to the actor."""
    routes = await InferenceRouteStore(session_factory).list(actor.email)
    return {"routes": [result(route) for route in routes]}


async def create_route(
    session_factory: Any,
    llm: Any,
    actor: ManagementActor,
    config: NamedRouteConfig,
    *,
    owner_scope: RouteScope | None = None,
    preview: bool = False,
) -> dict[str, Any]:
    """Validate targets and create a route in its authorized ownership scope.

    Every user may create private routes; global routes need an administrator.
    Without an explicit scope, an administrator's route with only shared
    providers is global and any other route is private.
    """
    actor.require_mutation()
    try:
        owner = actor.email if owner_scope == "user" else SYSTEM_USER_EMAIL
        if owner_scope is None:
            owners = await _target_owners(session_factory, actor, config, actor.email, set())
            shared_only = set(owners.values()) == {SYSTEM_USER_EMAIL}
            owner = SYSTEM_USER_EMAIL if shared_only and actor.role == "admin" else actor.email
        else:
            actor.require_owner(owner)
            owners = await _target_owners(session_factory, actor, config, owner, set())
        await validate_targets(llm, config, owners)
        if preview:
            return {"preview": True, "owner": owner, "config": config.model_dump(mode="json")}
        route = await InferenceRouteStore(session_factory).save(config, owner=owner)
        return result(route)
    except ValueError as exc:
        raise api_exception(422, "validation_error", str(exc)) from exc
    except IntegrityError as exc:
        raise api_exception(409, "route_conflict", "A route with this name already exists") from exc


async def update_route(
    session_factory: Any,
    llm: Any,
    actor: ManagementActor,
    route_id: str,
    payload: RouteUpdate,
    *,
    preview: bool = False,
) -> dict[str, Any]:
    """Replace a route using its atomic revision precondition."""
    actor.require_mutation()
    try:
        async with session_factory() as session:
            existing = await session.get(InferenceRoute, route_id)
            if existing is None or existing.owner_email not in {SYSTEM_USER_EMAIL, actor.email}:
                raise ValueError("Unknown or unavailable inference route")
            current_owner = existing.owner_email
            actor.require_owner(current_owner)
            retained = {
                (target.provider_id, target.model)
                for target in NamedRouteConfig.model_validate(existing.config).targets
            }
            if existing.revision != payload.expected_revision:
                raise ValueError("Inference route changed; read it again")
        owner = {
            None: current_owner,
            "global": SYSTEM_USER_EMAIL,
            "user": actor.email,
        }[payload.owner_scope]
        actor.require_owner(owner)
        owners = await _target_owners(session_factory, actor, payload.config, owner, retained)
        await validate_targets(llm, payload.config, owners)
        if preview:
            return {
                "preview": True,
                "route_id": route_id,
                "config": payload.config.model_dump(mode="json"),
            }
        route = await InferenceRouteStore(session_factory).save(
            payload.config,
            owner=owner,
            current_owner=current_owner,
            route_id=route_id,
            expected_revision=payload.expected_revision,
        )
        return result(route)
    except ValueError as exc:
        raise api_exception(409, "route_conflict", str(exc)) from exc
    except IntegrityError as exc:
        raise api_exception(409, "route_conflict", "A route with this name already exists") from exc


async def delete_route(
    session_factory: Any,
    actor: ManagementActor,
    route_id: str,
    expected_revision: int,
    *,
    preview: bool = False,
) -> dict[str, Any]:
    """Reject dependencies before compare-and-swap deletion."""
    actor.require_mutation()
    async with session_factory() as session:
        route = await session.get(InferenceRoute, route_id)
        if route is None or route.owner_email not in {SYSTEM_USER_EMAIL, actor.email}:
            raise api_exception(409, "route_conflict", "Route changed or no longer exists")
        actor.require_owner(route.owner_email)
        try:
            await InferenceRouteStore.assert_unreferenced(session, route)
        except ValueError as exc:
            raise api_exception(409, "route_conflict", str(exc)) from exc
        if route.revision != expected_revision:
            raise api_exception(409, "route_conflict", "Route changed; read it again")
        if preview:
            return {"preview": True, "route_id": route_id, "deleted": False}
        deleted = await session.execute(
            delete(InferenceRoute).where(
                InferenceRoute.route_id == route_id,
                InferenceRoute.owner_email == route.owner_email,
                InferenceRoute.revision == expected_revision,
            )
        )
        if not deleted.rowcount:
            raise api_exception(409, "route_conflict", "Route changed or no longer exists")
        await session.commit()
    return {"deleted": True}
