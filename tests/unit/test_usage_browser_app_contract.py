"""Fast witness for the native registration boundary reached by real app startup."""

from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from cognis.api.routes import auth as auth_routes
from cognis.api.routes.auth import me, router
from cognis.store.models import User
from cognis.tools.builtin.workflow import QUERY_USAGE_TOOL
from cognis.tools.registry import RegisteredTool, ToolRegistry
from tests.e2e.usage_checkpoint.seed import MEMBER


def test_query_usage_registers_with_the_real_native_registry() -> None:
    """The usage tool must not prevent an ordinary in-process executor from starting."""
    registry = ToolRegistry()
    registry.register(RegisteredTool(definition=QUERY_USAGE_TOOL))
    assert registry.get("query_usage") is not None


@pytest.mark.asyncio
async def test_auth_me_producer_returns_flat_identity_for_the_browser_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise the actual producer; browser acceptance supplies real authentication."""
    user = User(email=MEMBER, name="Usage browser member", role="user", is_active=True)

    @asynccontextmanager
    async def _session_factory():
        yield object()

    async def _get_user(_session: object, email: str) -> User | None:
        return user if email == MEMBER else None

    monkeypatch.setattr(auth_routes, "get_user", _get_user)
    app = SimpleNamespace(state=SimpleNamespace(session_factory=_session_factory))
    request = Request({"type": "http", "app": app, "state": {"user": user}})
    route = next(route for route in router.routes if route.path == "/api/auth/me")
    assert route.endpoint is me
    response = (await me(request)).model_dump()
    assert response == {"email": MEMBER, "name": user.name, "role": "user", "avatar_url": None}
    assert "user" not in response
