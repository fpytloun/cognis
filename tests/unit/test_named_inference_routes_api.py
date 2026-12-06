from cognis.store.queries import create_llm_provider
from tests.unit.test_model_routing_routes import _auth_headers, _create_test_client, _seed_user


def test_private_provider_route_save_and_ownership(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'private.db'}")
    with _create_test_client(monkeypatch, tmp_path) as client:
        app = client.app

        async def seed():
            await _seed_user(app, "admin@cognis.local", "admin")
            await _seed_user(app, "other@cognis.local", "admin")
            async with app.state.session_factory() as session:
                await create_llm_provider(
                    session,
                    provider_id="anthropic-sample",
                    display_name="Sample Anthropic",
                    owner_email="admin@cognis.local",
                    location="controller",
                    backend="litellm",
                    config={"preset": "anthropic", "models": [{"model_id": "claude-opus-5-5"}]},
                )
                await session.commit()

        client.portal.call(seed)
        admin = _auth_headers(app, email="admin@cognis.local", role="admin")
        other = _auth_headers(app, email="other@cognis.local", role="admin")
        config = {
            "name": "claude-opus-5-5",
            "targets": [
                {"provider_id": "anthropic-sample", "model": "claude-opus-5-5", "priority": 0}
            ],
        }
        assert (
            client.post("/api/v1/inference-routes", headers=other, json=config).status_code == 422
        )
        response = client.post("/api/v1/inference-routes", headers=admin, json=config)
        assert response.status_code == 200, response.text
        route = response.json()
        assert route["owner_scope"] == "user"
        assert client.get("/api/v1/inference-routes", headers=other).json()["routes"] == []
        assert len(client.get("/api/v1/inference-routes", headers=admin).json()["routes"]) == 1

        async def resolve():
            plan = await app.state.providers.llm.inference_plan(
                model="cognis/claude-opus-5-5", acting_user_email="admin@cognis.local"
            )
            assert plan.candidates[0].target.provider_id == "anthropic-sample"

        client.portal.call(resolve)
        path = f"/api/v1/inference-routes/{route['route_id']}"
        update = {"config": config, "expected_revision": 1}
        assert client.put(path, headers=other, json=update).status_code == 409
        assert client.put(path, headers=admin, json=update).status_code == 200
        assert client.delete(f"{path}?expected_revision=2", headers=other).status_code == 409
        assert client.delete(f"{path}?expected_revision=2", headers=admin).status_code == 200


def test_private_route_does_not_inherit_global_reference_guards(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'scope.db'}")
    with _create_test_client(monkeypatch, tmp_path) as client:
        app = client.app

        async def seed():
            from cognis.ownership import SYSTEM_USER_EMAIL
            from cognis.store.models import Agent
            from cognis.store.queries import upsert_model_routing

            await _seed_user(app, "admin@cognis.local", "admin")
            await _seed_user(app, "other@cognis.local", "admin")
            async with app.state.session_factory() as session:
                for provider, owner in (
                    ("shared", SYSTEM_USER_EMAIL),
                    ("personal", "admin@cognis.local"),
                ):
                    await create_llm_provider(
                        session,
                        provider_id=provider,
                        display_name=provider,
                        owner_email=owner,
                        location="controller",
                        backend="litellm",
                        config={"preset": "openai", "models": [{"model_id": "gpt-4o-mini"}]},
                    )
                await upsert_model_routing(
                    session,
                    task_type="classifier",
                    model="cognis/chat",
                    provider_id=None,
                    owner_email=SYSTEM_USER_EMAIL,
                )
                session.add(
                    Agent(
                        agent_id="other-chat",
                        owner_email="other@cognis.local",
                        name="Other",
                        llm_config={"model": "cognis/chat"},
                    )
                )
                await session.commit()

        client.portal.call(seed)
        admin = _auth_headers(app, email="admin@cognis.local", role="admin")
        shared = {
            "name": "chat",
            "targets": [{"provider_id": "shared", "model": "gpt-4o-mini", "priority": 0}],
        }
        global_response = client.post("/api/v1/inference-routes", headers=admin, json=shared)
        assert global_response.status_code == 200, global_response.text
        global_route = global_response.json()
        mixed = {
            **shared,
            "targets": [
                *shared["targets"],
                {"provider_id": "personal", "model": "gpt-4o-mini", "priority": 1},
            ],
        }
        private_response = client.post("/api/v1/inference-routes", headers=admin, json=mixed)
        assert private_response.status_code == 200, private_response.text
        private = private_response.json()
        assert private["owner_scope"] == "user"
        # Adding a personal target keeps an existing global route global.
        kept_global = client.put(
            f"/api/v1/inference-routes/{global_route['route_id']}",
            headers=admin,
            json={"config": mixed, "expected_revision": 1},
        )
        assert kept_global.status_code == 200, kept_global.text
        assert kept_global.json()["owner_scope"] == "global"
        assert (
            client.put(
                f"/api/v1/inference-routes/{private['route_id']}",
                headers=admin,
                json={"config": {**mixed, "name": "private-chat"}, "expected_revision": 1},
            ).status_code
            == 200
        )
        assert (
            client.delete(
                f"/api/v1/inference-routes/{private['route_id']}?expected_revision=2", headers=admin
            ).status_code
            == 200
        )
        assert (
            client.delete(
                f"/api/v1/inference-routes/{global_route['route_id']}?expected_revision=2",
                headers=admin,
            ).status_code
            == 409
        )

        async def switch_consumers_to_private():
            from sqlalchemy import delete

            from cognis.store.models import Agent, ModelRouting

            async with app.state.session_factory() as session:
                await session.execute(
                    delete(ModelRouting).where(ModelRouting.model == "cognis/chat")
                )
                agent = await session.get(Agent, "other-chat")
                agent.owner_email = "admin@cognis.local"
                await session.commit()

        client.portal.call(switch_consumers_to_private)
        private = client.post("/api/v1/inference-routes", headers=admin, json=mixed).json()
        assert (
            client.delete(
                f"/api/v1/inference-routes/{private['route_id']}?expected_revision=1", headers=admin
            ).status_code
            == 409
        )
        assert (
            client.put(
                f"/api/v1/inference-routes/{private['route_id']}",
                headers=admin,
                json={"config": {**mixed, "name": "blocked"}, "expected_revision": 1},
            ).status_code
            == 409
        )
        assert (
            client.delete(
                f"/api/v1/inference-routes/{global_route['route_id']}?expected_revision=2",
                headers=admin,
            ).status_code
            == 200
        )


def test_global_route_serves_each_user_only_their_eligible_targets(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'mixed.db'}")
    with _create_test_client(monkeypatch, tmp_path) as client:
        app = client.app

        async def seed():
            from cognis.ownership import SYSTEM_USER_EMAIL

            await _seed_user(app, "admin@cognis.local", "admin")
            await _seed_user(app, "other@cognis.local", "admin")
            await _seed_user(app, "user@cognis.local", "user")
            async with app.state.session_factory() as session:
                for provider, owner in (
                    ("shared", SYSTEM_USER_EMAIL),
                    ("personal", "admin@cognis.local"),
                    ("other-personal", "other@cognis.local"),
                ):
                    await create_llm_provider(
                        session,
                        provider_id=provider,
                        display_name=provider,
                        owner_email=owner,
                        location="controller",
                        backend="litellm",
                        config={
                            "preset": "openai",
                            "models": [{"model_id": "gpt-4o-mini"}, {"model_id": "gpt-4.1-mini"}],
                        },
                    )
                await session.commit()

        client.portal.call(seed)
        admin = _auth_headers(app, email="admin@cognis.local", role="admin")
        other = _auth_headers(app, email="other@cognis.local", role="admin")
        user = _auth_headers(app, email="user@cognis.local")
        personal_only = {
            "name": "mixed",
            "targets": [{"provider_id": "personal", "model": "gpt-4o-mini", "priority": 0}],
        }
        rejected = client.post(
            "/api/v1/inference-routes",
            headers=admin,
            json={**personal_only, "owner_scope": "global"},
        )
        assert rejected.status_code == 422
        mixed = {
            "name": "mixed",
            "targets": [
                {"provider_id": "personal", "model": "gpt-4o-mini", "priority": 0},
                {"provider_id": "shared", "model": "gpt-4o-mini", "priority": 1},
            ],
        }
        created = client.post(
            "/api/v1/inference-routes", headers=admin, json={**mixed, "owner_scope": "global"}
        )
        assert created.status_code == 200, created.text
        route = created.json()
        assert route["owner_scope"] == "global"
        assert [
            r["reference"]
            for r in client.get("/api/v1/inference-routes", headers=user).json()["routes"]
        ] == ["cognis/mixed"]

        async def candidates(email: str) -> list[str]:
            plan = await app.state.providers.llm.inference_plan(
                model="cognis/mixed", acting_user_email=email
            )
            return [candidate.target.provider_id for candidate in plan.candidates]

        assert client.portal.call(candidates, "admin@cognis.local") == ["personal", "shared"]
        assert client.portal.call(candidates, "user@cognis.local") == ["shared"]
        assert client.portal.call(candidates, "other@cognis.local") == ["shared"]

        path = f"/api/v1/inference-routes/{route['route_id']}"
        # Another admin keeps the existing private target and may add their own
        # provider, but cannot pick another model on someone else's provider.
        foreign_model = {
            **mixed,
            "targets": [
                {"provider_id": "personal", "model": "gpt-4.1-mini", "priority": 0},
                mixed["targets"][1],
            ],
        }
        assert (
            client.put(
                path, headers=other, json={"config": foreign_model, "expected_revision": 1}
            ).status_code
            == 409
        )
        added = {
            **mixed,
            "targets": [
                *mixed["targets"],
                {"provider_id": "other-personal", "model": "gpt-4o-mini", "priority": 2},
            ],
        }
        retained = client.put(path, headers=other, json={"config": mixed, "expected_revision": 1})
        assert retained.status_code == 200, retained.text
        added_response = client.put(
            path, headers=other, json={"config": added, "expected_revision": 2}
        )
        assert added_response.status_code == 200, added_response.text
        assert client.portal.call(candidates, "other@cognis.local") == ["shared", "other-personal"]
        assert client.portal.call(candidates, "admin@cognis.local") == ["personal", "shared"]

        async def live_session(status: str) -> None:
            from sqlalchemy import update

            from cognis.store.models import Session
            from cognis.store.queries import create_conversation, create_session

            async with app.state.session_factory() as session:
                if status == "active":
                    from cognis.store.models import Agent

                    session.add(
                        Agent(
                            agent_id="chat-agent",
                            owner_email="user@cognis.local",
                            name="Chat",
                            llm_config={},
                        )
                    )
                    await session.flush()
                    conversation = await create_conversation(
                        session, "user@cognis.local", "chat-agent", "web"
                    )
                    await create_session(
                        session,
                        conversation.conversation_id,
                        "user@cognis.local",
                        "chat-agent",
                        model_override="cognis/mixed",
                    )
                else:
                    await session.execute(update(Session).values(status=status))
                await session.commit()

        # A route another user selected in a live session cannot become private.
        client.portal.call(live_session, "active")
        assert (
            client.put(
                path,
                headers=admin,
                json={"config": mixed, "expected_revision": 3, "owner_scope": "user"},
            ).status_code
            == 409
        )
        client.portal.call(live_session, "completed")
        # Narrowing to private needs targets the new owner may use.
        assert (
            client.put(
                path,
                headers=admin,
                json={"config": added, "expected_revision": 3, "owner_scope": "user"},
            ).status_code
            == 409
        )
        narrowed = client.put(
            path,
            headers=admin,
            json={"config": mixed, "expected_revision": 3, "owner_scope": "user"},
        )
        assert narrowed.status_code == 200, narrowed.text
        assert narrowed.json()["owner_scope"] == "user"
        assert client.get("/api/v1/inference-routes", headers=user).json()["routes"] == []
        widened = client.put(
            path,
            headers=admin,
            json={"config": mixed, "expected_revision": 4, "owner_scope": "global"},
        )
        assert widened.status_code == 200, widened.text
        assert widened.json()["owner_scope"] == "global"


def test_named_route_crud_role_reference_and_authorization(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'routes.db'}")
    with _create_test_client(monkeypatch, tmp_path) as client:
        app = client.app

        async def seed():
            await _seed_user(app, "admin@cognis.local", "admin")
            await _seed_user(app, "user@cognis.local", "user")
            async with app.state.session_factory() as session:
                for provider_id in ("first", "second"):
                    await create_llm_provider(
                        session,
                        provider_id=provider_id,
                        display_name=provider_id,
                        location="controller",
                        backend="litellm",
                        config={"preset": "openai", "models": [{"model_id": "gpt-4o-mini"}]},
                    )
                await session.commit()

        client.portal.call(seed)
        admin = _auth_headers(app, email="admin@cognis.local", role="admin")
        user = _auth_headers(app, email="user@cognis.local")
        config = {
            "name": "chat",
            "targets": [
                {"provider_id": "first", "model": "gpt-4o-mini", "priority": 0},
                {"provider_id": "second", "model": "gpt-4o-mini", "priority": 1},
            ],
        }
        # A user can manage a private route of shared providers but never a global one.
        assert (
            client.post(
                "/api/v1/inference-routes",
                json={**config, "name": "mine", "owner_scope": "global"},
                headers=user,
            ).status_code
            == 403
        )
        own = client.post("/api/v1/inference-routes", json={**config, "name": "mine"}, headers=user)
        assert own.status_code == 200, own.text
        assert own.json()["owner_scope"] == "user"
        assert [
            r["reference"]
            for r in client.get("/api/v1/inference-routes", headers=admin).json()["routes"]
        ] == []
        own_path = f"/api/v1/inference-routes/{own.json()['route_id']}"
        assert (
            client.put(
                own_path,
                headers=user,
                json={
                    "config": {**config, "name": "mine"},
                    "expected_revision": 1,
                    "owner_scope": "global",
                },
            ).status_code
            == 403
        )
        assert (
            client.put(
                own_path,
                headers=user,
                json={"config": {**config, "name": "mine"}, "expected_revision": 1},
            ).status_code
            == 200
        )
        assert client.delete(f"{own_path}?expected_revision=2", headers=user).status_code == 200
        response = client.post("/api/v1/inference-routes", json=config, headers=admin)
        assert response.status_code == 200, response.text
        route = response.json()
        assert route["reference"] == "cognis/chat"
        assert client.get("/api/v1/inference-routes", headers=user).json()["routes"]
        assert (
            client.post("/api/v1/inference-routes", json=config, headers=admin).status_code == 409
        )
        global_path = f"/api/v1/inference-routes/{route['route_id']}"
        assert (
            client.put(
                global_path, headers=user, json={"config": config, "expected_revision": 1}
            ).status_code
            == 403
        )
        assert client.delete(f"{global_path}?expected_revision=1", headers=user).status_code == 403
        routed = client.put(
            "/api/v1/model-routing",
            headers=admin,
            json={"classifier": {"model": "cognis/chat"}},
        )
        assert routed.status_code == 200, routed.text

        async def verify_reference():
            from sqlalchemy import select

            from cognis.store.models import ModelRouting

            async with app.state.session_factory() as session:
                rows = (await session.scalars(select(ModelRouting))).all()
                assert any(row.model == "cognis/chat" for row in rows), [
                    (row.task_type, row.model, row.provider_id) for row in rows
                ]

        client.portal.call(verify_reference)
        # A user's same-named private route shadows cognis/chat for that user
        # but does not replace the admin's global task binding.
        shadow = client.post(
            "/api/v1/inference-routes",
            headers=user,
            json={**config, "targets": config["targets"][1:]},
        )
        assert shadow.status_code == 200, shadow.text

        async def plan_route_ids() -> tuple[str, str]:
            llm = app.state.providers.llm
            bound = await llm.inference_plan(
                task_type="classifier", acting_user_email="user@cognis.local"
            )
            direct = await llm.inference_plan(
                model="cognis/chat", acting_user_email="user@cognis.local"
            )
            return bound.binding_reference, direct.binding_reference

        assert client.portal.call(plan_route_ids) == (
            route["route_id"],
            shadow.json()["route_id"],
        )
        assert (
            client.delete(
                f"/api/v1/inference-routes/{shadow.json()['route_id']}?expected_revision=1",
                headers=user,
            ).status_code
            == 200
        )
        route_id = route["route_id"]
        update = {"config": config, "expected_revision": route["revision"]}
        assert (
            client.put(
                f"/api/v1/inference-routes/{route_id}", json=update, headers=admin
            ).status_code
            == 200
        )
        assert (
            client.put(
                f"/api/v1/inference-routes/{route_id}", json=update, headers=admin
            ).status_code
            == 409
        )
        assert (
            client.delete(
                f"/api/v1/inference-routes/{route_id}?expected_revision=1", headers=admin
            ).status_code
            == 409
        )
        assert (
            client.delete(
                f"/api/v1/inference-routes/{route_id}?expected_revision=2", headers=admin
            ).status_code
            == 409
        )
        assert (
            client.put(
                f"/api/v1/inference-routes/{route_id}",
                headers=admin,
                json={"config": {**config, "name": "renamed"}, "expected_revision": 2},
            ).status_code
            == 409
        )
        assert (
            client.put(
                "/api/v1/model-routing",
                headers=admin,
                json={"classifier": {"model": "first/gpt-4o-mini"}},
            ).status_code
            == 200
        )
        assert (
            client.delete(
                f"/api/v1/inference-routes/{route_id}?expected_revision=2", headers=admin
            ).status_code
            == 200
        )
