"""Controller-only usage tool acting with the runtime user's usage authority."""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError

from cognis.core.tool_arguments import validate_tool_arguments
from cognis.core.usage.access import UsageAccessError
from cognis.core.usage.availability import UsageResolutionError
from cognis.core.usage.query_models import UsageToolArguments
from cognis.core.usage.query_service_errors import UsageQueryError
from cognis.tools.builtin.workflow import QUERY_USAGE_TOOL


def build_usage_tool_handlers(service: Any, runtime_access: Any) -> dict[str, Any]:
    """Query as the trusted runtime user, never as an identity from tool arguments.

    The usage service authorizes this user exactly as it authorizes the same user's
    REST requests; tool exposure decides which agents may call it.
    """

    async def query_usage(arguments: dict[str, Any], context: Any) -> dict[str, Any]:
        validation = validate_tool_arguments(
            "query_usage",
            arguments,
            schema=QUERY_USAGE_TOOL.parameters,
        )
        if validation:
            return validation.as_tool_result()
        if service is None:
            return {
                "error": "usage_service_unavailable",
                "message": "Usage service is not composed",
            }
        if runtime_access is None or not runtime_access.user_email:
            return {
                "error": "usage_access_denied",
                "message": "Acting user is unavailable",
            }
        actor = runtime_access.user_email
        try:
            request = UsageToolArguments.model_validate(arguments).request
            method = getattr(service, request.operation)
            result = (
                await method(actor, request.provider_id, request.query)
                if request.operation == "provider_history"
                else await method(actor, request.query)
            )
            return dict(result.model_dump(mode="json"))
        except UsageAccessError:
            return {
                "error": "usage_access_denied",
                "message": "Usage scope is not currently authorized",
            }
        except UsageQueryError as exc:
            return {"error": exc.code, "message": str(exc)}
        except UsageResolutionError as exc:
            return {"error": exc.code, "message": str(exc)}
        except ValidationError:
            return {"error": "invalid_usage_arguments", "message": "Usage arguments are invalid"}

    return {"query_usage": query_usage}
