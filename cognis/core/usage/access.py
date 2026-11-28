"""Fresh usage-domain authorization without transcript or credential authority."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from cognis.core.project_access import resolve_project_role_by_id, role_satisfies
from cognis.core.usage.query_models import UsageFilters, UsageMode, UsageScope
from cognis.models.usage import UsageIdentity
from cognis.store.models import User


class UsageAccessError(ValueError):
    """A usage query cannot be served under current authority."""


@dataclass(frozen=True, slots=True)
class AuthorizedUsageScope:
    """Request-local authority. Never cache this across requests or cursors."""

    actor: str
    mode: UsageMode
    project_id: str | None
    consumer: str | None

    @property
    def sensitive_provenance(self) -> bool:
        """Only own-personal/admin reads may reveal safe client/key provenance."""
        return self.mode != "project"

    def check_filters(self, filters: UsageFilters) -> None:
        """Reject scope expansion before constructing any analytical statement."""
        if self.mode == "personal" and filters.subject_emails not in (None, [self.actor]):
            raise UsageAccessError("Personal usage is limited to the authenticated consumer")
        if self.mode == "personal" and filters.subject_keys:
            consumer = UsageIdentity(
                principal_type="user", usage_subject_kind="user", usage_subject_id=self.actor
            ).usage_subject_key
            if filters.subject_keys != [consumer]:
                raise UsageAccessError("Personal usage is limited to the authenticated consumer")
        if self.mode != "admin" and filters.provider_owner_emails:
            raise UsageAccessError("Provider-owner filtering requires usage-admin authority")
        if self.mode == "project" and (filters.key_ids or filters.client_ids):
            raise UsageAccessError("Client/key filters are unavailable in project usage")
        if self.project_id and filters.project_ids not in (None, [self.project_id]):
            raise UsageAccessError("Project filter exceeds the applied scope")


async def authorize_usage(
    session: AsyncSession,
    *,
    actor: str,
    requested: UsageScope,
    actor_role: str | None = None,
) -> AuthorizedUsageScope:
    """Resolve authority from current DB state on every response/continuation.

    REST requests and agent tool calls both authorize as the acting user. This
    operation grants usage visibility only. Project queries must additionally
    join current project-visible resources before grouping, including for authors.
    """
    user = (
        await session.execute(
            select(
                User.email,
                User.role,
                User.is_active,
                User.disabled_at,
            ).where(User.email == actor)
        )
    ).one_or_none()
    if user is None or not user.is_active or user.disabled_at is not None:
        raise UsageAccessError("Usage access is unavailable")
    if requested.mode == "admin" and (
        user.role != "admin" or (actor_role is not None and actor_role != "admin")
    ):
        raise UsageAccessError("Usage-admin authority is required")
    if requested.project_id and requested.mode != "admin":
        _project, resolution = await resolve_project_role_by_id(
            session, requested.project_id, actor
        )
        if not role_satisfies(resolution.role, "view"):
            raise UsageAccessError("Project usage is unavailable")
    return AuthorizedUsageScope(
        actor=actor,
        mode=requested.mode,
        project_id=requested.project_id,
        consumer=actor if requested.mode == "personal" else None,
    )


def require_quota_history(scope: AuthorizedUsageScope, *, provider_owner_email: str) -> None:
    """Sharing a provider or project never grants account-wide history."""
    if scope.mode == "project":
        raise UsageAccessError("Account history is unavailable in project usage")
    if scope.mode != "admin" and provider_owner_email != scope.actor:
        raise UsageAccessError("Account history requires provider ownership")
