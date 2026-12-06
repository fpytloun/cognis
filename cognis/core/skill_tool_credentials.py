"""Resolve the credentials a skill program tool declares, for one call."""

from __future__ import annotations

from typing import Any

from cognis.models.agent import AgentDefinition
from cognis.models.credential import CredentialAccessError
from cognis.models.skill import SkillProgramCredential
from cognis.ownership import is_shared_owner_email
from cognis.store.queries import get_agent

CREDENTIAL_UNAVAILABLE = "credential_unavailable"


def _unavailable(credential: SkillProgramCredential, reason: str) -> CredentialAccessError:
    return CredentialAccessError(
        CREDENTIAL_UNAVAILABLE,
        f"Credential '{credential.id}' is unavailable to this agent: {reason}",
        credential_id=credential.id,
        field=credential.field,
        hint=(
            f"Store it with request_credential using credential_id '{credential.id}' and "
            f"field '{credential.field}', and grant it to the agent."
        ),
    )


async def resolve_skill_tool_credentials(
    *,
    session_factory: Any,
    credentials: Any,
    user_email: str,
    agent_id: str,
    declarations: list[dict[str, Any]],
) -> dict[str, str]:
    """Return ``{env: value}`` for the declared credentials, or fail closed.

    Uses the calling agent's durable grants and the canonical credential
    resolver, as MCP credential bindings do; never caller-supplied permissions.
    """
    declared = [SkillProgramCredential.model_validate(item) for item in declarations]
    if not declared:
        return {}
    first = declared[0]
    if credentials is None or session_factory is None:
        raise _unavailable(first, "credential resolution is not available")
    if is_shared_owner_email(user_email):
        raise _unavailable(first, "shared owners have no personal credentials")
    async with session_factory() as session:
        row = await get_agent(session, agent_id)
    if row is None or row.owner_email != user_email or row.status != "active":
        raise _unavailable(first, "only the agent owner's own active agent can use credentials")
    agent = AgentDefinition(
        agent_id=row.agent_id,
        owner_email=user_email,
        name=row.name,
        permissions=row.permissions or {},
    )
    granted = set(agent.permissions.allowed_credentials if agent.permissions else [])
    environment: dict[str, str] = {}
    for credential in declared:
        if credential.id not in granted:
            raise _unavailable(credential, "not granted")
        try:
            resolved = await credentials.resolve_ref(
                f"$credential:{credential.id}.{credential.field}",
                agent=agent,
                user_email=user_email,
            )
        except CredentialAccessError as exc:
            raise _unavailable(credential, exc.code) from exc
        except Exception as exc:
            # Provider errors may carry secret-bearing payloads; never echo them.
            raise _unavailable(credential, "it could not be resolved") from exc
        value = resolved.value
        if not isinstance(value, str) or not value or "\x00" in value:
            raise _unavailable(credential, f"field '{credential.field}' is not a text value")
        environment[credential.env] = value
    return environment


__all__ = ["CREDENTIAL_UNAVAILABLE", "resolve_skill_tool_credentials"]
