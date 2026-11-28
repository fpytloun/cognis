"""Unit tests for built-in memory tools."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import respx

from cognis.core.memory_aliases import MemoryAliasState
from cognis.models.tool import ToolCapability, stable_tool_id
from cognis.providers.memory.mnemory import MnemoryHTTPStatusError, MnemoryProvider
from cognis.tools.builtin.memory import (
    ALL_MEMORY_TOOLS,
    MEMORY_DELETE_TOOL,
    handle_memory_tool,
    is_memory_tool,
    memory_tools,
)
from cognis.tools.builtin.tool_search import search_inventory


class TestMemoryToolDefinitions:
    """Test memory tool definitions."""

    def test_memory_tools_count(self) -> None:
        defs = memory_tools()
        assert len(defs) == 15

    def test_all_have_builtin_source(self) -> None:
        for tool in ALL_MEMORY_TOOLS:
            assert tool.source.type == "builtin"

    def test_all_have_memory_category(self) -> None:
        for tool in ALL_MEMORY_TOOLS:
            assert tool.category == "memory"

    def test_tool_names(self) -> None:
        names = {t.name for t in ALL_MEMORY_TOOLS}
        assert names == {
            "memory_search",
            "memory_find",
            "memory_ask",
            "memory_add",
            "memory_add_batch",
            "memory_update",
            "memory_delete",
            "memory_list",
            "memory_categories",
            "memory_recent",
            "memory_save_artifact",
            "memory_get_artifact",
            "memory_get_artifact_url",
            "memory_list_artifacts",
            "memory_delete_artifact",
        }

    def test_is_memory_tool(self) -> None:
        assert is_memory_tool("memory_search") is True
        assert is_memory_tool("memory_add") is True
        assert is_memory_tool("bash") is False
        assert is_memory_tool("read") is False

    def test_read_only_tools(self) -> None:
        read_only = {t.name for t in ALL_MEMORY_TOOLS if t.read_only}
        assert read_only == {
            "memory_search",
            "memory_find",
            "memory_ask",
            "memory_list",
            "memory_categories",
            "memory_recent",
            "memory_get_artifact",
            "memory_get_artifact_url",
            "memory_list_artifacts",
        }

    def test_write_tools(self) -> None:
        write = {t.name for t in ALL_MEMORY_TOOLS if not t.read_only}
        assert write == {
            "memory_add",
            "memory_add_batch",
            "memory_update",
            "memory_delete",
            "memory_save_artifact",
            "memory_delete_artifact",
        }

    def test_memory_delete_is_destructive_and_non_bypassable(self) -> None:
        assert MEMORY_DELETE_TOOL.capabilities == [
            ToolCapability.WRITE,
            ToolCapability.DESTRUCTIVE,
        ]
        assert MEMORY_DELETE_TOOL.non_bypassable is True

    def test_memory_delete_is_discoverable_by_forget_synonyms(self) -> None:
        matches = search_inventory(
            ALL_MEMORY_TOOLS,
            "forget remove stored memory",
            category="memory",
            already_visible_tool_ids={
                stable_tool_id(tool) for tool in ALL_MEMORY_TOOLS if tool.name != "memory_delete"
            },
        )

        assert [match["name"] for match in matches] == ["memory_delete"]


class TestMemoryToolHandlers:
    """Test memory tool handler dispatch."""

    def _mock_provider(self, response_data: Any = None) -> MagicMock:
        """Create a mock Mnemory provider with Stage 22 provider methods."""
        provider = MagicMock()
        payload = response_data or {}
        provider.search_memories_tool = AsyncMock(return_value=payload)
        provider.find_memories_tool = AsyncMock(return_value=payload)
        provider.ask_memories_tool = AsyncMock(return_value=payload)
        provider.add_memory_tool = AsyncMock(return_value=payload)
        provider.add_memory_batch_tool = AsyncMock(return_value=payload)
        provider.update_memory_tool = AsyncMock(return_value=payload)
        provider.delete_memory_tool = AsyncMock(return_value=None)
        provider.list_memories_tool = AsyncMock(return_value=payload)
        provider.memory_categories_tool = AsyncMock(return_value=payload)
        provider.recent_memories_tool = AsyncMock(return_value=payload)
        provider.save_memory_artifact_tool = AsyncMock(return_value=payload)
        provider.get_memory_artifact_tool = AsyncMock(return_value=payload)
        provider.list_memory_artifacts_tool = AsyncMock(return_value=payload)
        provider.get_memory_artifact_url_tool = AsyncMock(return_value=payload)
        provider.delete_memory_artifact_tool = AsyncMock(return_value=None)
        provider.get_memories_by_ids_tool = AsyncMock(return_value=payload)

        return provider

    @staticmethod
    def _aliases(memory_id: str, *, native: bool = False) -> MemoryAliasState:
        aliases = MemoryAliasState()
        metadata = {"revision_id": "revision-1"} if native else {}
        _, delta = aliases.plan_records([{"id": memory_id, "memory": "Fact", "metadata": metadata}])
        assert aliases.apply(delta)
        return aliases

    @pytest.mark.asyncio()
    async def test_memory_search(self) -> None:
        provider = self._mock_provider({"results": [{"content": "test"}]})
        result = await handle_memory_tool(
            "memory_search", {"query": "test"}, provider, "agent1", "user@test.com"
        )
        assert not result.is_error
        provider.search_memories_tool.assert_awaited_once_with(
            {"query": "test"}, agent_id="agent1", user_email="user@test.com"
        )

    @pytest.mark.asyncio()
    async def test_memory_add(self) -> None:
        provider = self._mock_provider({"memory_id": "mem_123"})
        result = await handle_memory_tool(
            "memory_add", {"content": "test fact"}, provider, "agent1", "user@test.com"
        )
        assert not result.is_error
        provider.add_memory_tool.assert_awaited_once_with(
            {"content": "test fact"}, agent_id="agent1", user_email="user@test.com"
        )

    @pytest.mark.asyncio()
    async def test_memory_delete(self) -> None:
        provider = self._mock_provider()
        result = await handle_memory_tool(
            "memory_delete", {"memory_id": "mem_123"}, provider, "agent1", "user@test.com"
        )
        assert not result.is_error
        assert "deleted" in result.output
        provider.delete_memory_tool.assert_awaited_once_with(
            "mem_123", agent_id="agent1", user_email="user@test.com"
        )

    @pytest.mark.asyncio()
    async def test_memory_delete_requires_memory_id(self) -> None:
        provider = self._mock_provider()
        result = await handle_memory_tool(
            "memory_delete", {"memory_id": "  "}, provider, "agent1", "user@test.com"
        )
        assert result.is_error
        assert "memory_id is required" in result.output
        provider.delete_memory_tool.assert_not_awaited()

    @pytest.mark.asyncio()
    async def test_memory_list(self) -> None:
        provider = self._mock_provider({"items": []})
        result = await handle_memory_tool(
            "memory_list", {"limit": 10}, provider, "agent1", "user@test.com"
        )
        assert not result.is_error
        provider.list_memories_tool.assert_awaited_once_with(
            params={"limit": 10}, agent_id="agent1", user_email="user@test.com"
        )

    @pytest.mark.asyncio()
    async def test_memory_categories(self) -> None:
        provider = self._mock_provider({"categories": []})
        result = await handle_memory_tool(
            "memory_categories", {}, provider, "agent1", "user@test.com"
        )
        assert not result.is_error
        provider.memory_categories_tool.assert_awaited_once_with(
            agent_id="agent1", user_email="user@test.com"
        )

    @pytest.mark.asyncio()
    async def test_memory_update(self) -> None:
        provider = self._mock_provider({"memory_id": "mem_123"})
        result = await handle_memory_tool(
            "memory_update",
            {"memory_id": "mem_123", "content": "updated"},
            provider,
            "agent1",
            "user@test.com",
        )
        assert not result.is_error
        provider.update_memory_tool.assert_awaited_once_with(
            "mem_123",
            {"content": "updated"},
            agent_id="agent1",
            user_email="user@test.com",
        )

    @pytest.mark.asyncio()
    async def test_memory_save_artifact(self) -> None:
        provider = self._mock_provider({"artifact_id": "art_123"})
        result = await handle_memory_tool(
            "memory_save_artifact",
            {"memory_id": "mem_123", "content": "detailed report"},
            provider,
            "agent1",
            "user@test.com",
        )
        assert not result.is_error
        provider.save_memory_artifact_tool.assert_awaited_once_with(
            "mem_123",
            {"content": "detailed report"},
            agent_id="agent1",
            user_email="user@test.com",
        )

    @pytest.mark.asyncio()
    async def test_memory_get_artifact(self) -> None:
        provider = self._mock_provider({"content": "report text"})
        result = await handle_memory_tool(
            "memory_get_artifact",
            {"memory_id": "mem_123", "artifact_id": "art_123"},
            provider,
            "agent1",
            "user@test.com",
        )
        assert not result.is_error
        provider.get_memory_artifact_tool.assert_awaited_once()

    @pytest.mark.asyncio()
    async def test_memory_get_artifact_url(self) -> None:
        provider = self._mock_provider({"url": "https://example.com/dl", "expires_in": 3600})
        result = await handle_memory_tool(
            "memory_get_artifact_url",
            {"memory_id": "mem_123", "artifact_id": "art_456"},
            provider,
            "agent1",
            "user@test.com",
        )
        assert not result.is_error
        provider.get_memory_artifact_url_tool.assert_awaited_once_with(
            "mem_123",
            "art_456",
            payload={},
            agent_id="agent1",
            user_email="user@test.com",
        )

    @pytest.mark.asyncio()
    async def test_memory_get_artifact_url_with_ttl(self) -> None:
        provider = self._mock_provider({"url": "https://example.com/dl", "expires_in": 7200})
        result = await handle_memory_tool(
            "memory_get_artifact_url",
            {"memory_id": "mem_123", "artifact_id": "art_456", "ttl": 7200},
            provider,
            "agent1",
            "user@test.com",
        )
        assert not result.is_error
        provider.get_memory_artifact_url_tool.assert_awaited_once_with(
            "mem_123",
            "art_456",
            payload={"ttl": 7200},
            agent_id="agent1",
            user_email="user@test.com",
        )

    @pytest.mark.asyncio()
    async def test_unknown_memory_tool(self) -> None:
        provider = self._mock_provider()
        result = await handle_memory_tool(
            "memory_nonexistent", {}, provider, "agent1", "user@test.com"
        )
        assert result.is_error
        assert "Unknown memory tool" in result.output

    @pytest.mark.asyncio()
    async def test_provider_error_handled(self) -> None:
        provider = self._mock_provider()
        provider.search_memories_tool = AsyncMock(side_effect=Exception("Connection refused"))
        result = await handle_memory_tool(
            "memory_search", {"query": "test"}, provider, "agent1", "user@test.com"
        )
        assert result.is_error
        assert "failed" in result.output.lower()

    @pytest.mark.asyncio()
    async def test_memory_search_projects_ids_and_returns_durable_delta(self) -> None:
        memory_id = "01234567-89ab-4def-8123-456789abcdef"
        provider = self._mock_provider(
            {"results": [{"id": memory_id, "memory": "Fact", "score": 0.8}]}
        )
        aliases = MemoryAliasState()

        result = await handle_memory_tool(
            "memory_search",
            {"query": "fact"},
            provider,
            "agent1",
            "user@test.com",
            aliases,
        )

        assert memory_id not in result.output
        assert json.loads(result.output)["results"][0]["id"] == "m1"
        assert result.metadata["memory_aliases"]["bindings"][0]["memory_id"] == memory_id

    @pytest.mark.asyncio()
    @pytest.mark.parametrize(
        ("tool_name", "arguments", "provider_method"),
        [
            ("memory_find", {"question": "fact"}, "find_memories_tool"),
            (
                "memory_ask",
                {"question": "fact", "include_memories": True},
                "ask_memories_tool",
            ),
            ("memory_list", {}, "list_memories_tool"),
            ("memory_add", {"content": "Fact"}, "add_memory_tool"),
            (
                "memory_add_batch",
                {"memories": [{"content": "Fact"}]},
                "add_memory_batch_tool",
            ),
        ],
    )
    async def test_all_structured_record_results_project_ids(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        provider_method: str,
    ) -> None:
        memory_id = "01234567-89ab-4def-8123-456789abcdef"
        provider = self._mock_provider(
            {"results": [{"id": memory_id, "memory": "Fact", "metadata": {}}]}
        )

        result = await handle_memory_tool(
            tool_name,
            arguments,
            provider,
            aliases=MemoryAliasState(),
        )

        assert not result.is_error
        assert memory_id not in result.output
        assert '"id": "m1"' in result.output
        getattr(provider, provider_method).assert_awaited_once()

    @pytest.mark.asyncio()
    @pytest.mark.parametrize("id_field", ["id", "memory_id"])
    async def test_add_projects_flat_result_and_preserves_mode(self, id_field: str) -> None:
        memory_id = "01234567-89ab-4def-8123-456789abcdef"
        provider = self._mock_provider({id_field: memory_id, "memory": "Fact", "infer": False})
        provider.get_memories_by_ids_tool.return_value = {
            "results": [{"id": memory_id, "memory": "Fact", "metadata": {}}]
        }

        result = await handle_memory_tool(
            "memory_add",
            {"content": "Fact"},
            provider,
            aliases=MemoryAliasState(),
        )

        assert not result.is_error
        assert memory_id not in result.output
        payload = json.loads(result.output)
        assert payload[id_field] == "m1"
        assert payload["infer"] is False

    @pytest.mark.asyncio()
    @pytest.mark.parametrize("batch", [False, True])
    @pytest.mark.parametrize("reported_infer", [None, False, True])
    async def test_add_reports_only_the_inference_mode_returned_by_mnemory(
        self, batch: bool, reported_infer: bool | None
    ) -> None:
        memory_id = "01234567-89ab-4def-8123-456789abcdef"
        record = {"id": memory_id, "memory": "Send not confirmed."}
        reply: dict[str, Any] = {"results": [{**record, "event": "ADD"}]}
        if reported_infer is not None:
            reply["infer"] = reported_infer
        item = {"content": "Send not confirmed.", "infer": False, "role": "assistant"}
        arguments = {"memories": [item]} if batch else item
        base = "https://mnemory.test"
        auth = MagicMock()
        auth.sign_service_jwt.return_value = "token"
        provider = MnemoryProvider(base, auth)
        try:
            with respx.mock:
                add = respx.post(f"{base}/api/memories" + ("/batch" if batch else ""))
                add.respond(json=[reply] if batch else reply)
                respx.post(f"{base}/api/memories/by-ids").respond(json={"results": [record]})
                result = await handle_memory_tool(
                    "memory_add_batch" if batch else "memory_add",
                    arguments,
                    provider,
                    "agent1",
                    "user@test.com",
                    MemoryAliasState(),
                )
                assert json.loads(add.calls.last.request.content) == arguments
        finally:
            await provider.client.aclose()

        assert not result.is_error
        assert memory_id not in result.output
        payload = json.loads(result.output)
        if batch:
            (payload,) = payload
        assert payload["results"][0]["id"] == "m1"
        if reported_infer is None:
            assert "infer" not in payload
        else:
            assert payload["infer"] is reported_infer

    @pytest.mark.asyncio()
    @pytest.mark.parametrize("batch", [False, True])
    async def test_add_refresh_failure_reports_success_without_canonical_ids(
        self, batch: bool
    ) -> None:
        memory_id = "01234567-89ab-4def-8123-456789abcdef"
        payload = {"memory_id": memory_id, "memory": "Fact"}
        provider = self._mock_provider([payload] if batch else payload)
        provider.get_memories_by_ids_tool.side_effect = RuntimeError("unavailable")

        result = await handle_memory_tool(
            "memory_add_batch" if batch else "memory_add",
            {"memories": [{"content": "Fact"}]} if batch else {"content": "Fact"},
            provider,
            aliases=MemoryAliasState(),
        )

        assert not result.is_error
        assert memory_id not in result.output
        assert "Search again" in result.output

    @pytest.mark.asyncio()
    @pytest.mark.parametrize(
        ("tool_name", "arguments"),
        [
            ("memory_update", {"content": "Changed"}),
            ("memory_save_artifact", {"content": "Body"}),
            ("memory_delete_artifact", {"artifact_id": "art_1"}),
        ],
    )
    async def test_mutation_refresh_failure_invalidates_old_alias(
        self, tool_name: str, arguments: dict[str, Any]
    ) -> None:
        memory_id = "01234567-89ab-4def-8123-456789abcdef"
        provider = self._mock_provider({"memory_id": memory_id})
        provider.get_memories_by_ids_tool.side_effect = [
            {
                "results": [
                    {
                        "id": memory_id,
                        "memory": "Fact",
                        "metadata": {"revision_id": "revision-1"},
                    }
                ]
            },
            RuntimeError("unavailable"),
        ]
        aliases = self._aliases(memory_id, native=True)

        result = await handle_memory_tool(
            tool_name,
            {"memory_id": "m1", **arguments},
            provider,
            aliases=aliases,
        )

        assert not result.is_error
        assert memory_id not in result.output
        assert result.metadata["memory_aliases"]["invalidated"] == ["m1"]

    @pytest.mark.asyncio()
    @pytest.mark.parametrize(
        ("tool_name", "arguments", "provider_method"),
        [
            ("memory_update", {"content": "new"}, "update_memory_tool"),
            ("memory_delete", {}, "delete_memory_tool"),
            ("memory_save_artifact", {"content": "body"}, "save_memory_artifact_tool"),
            (
                "memory_get_artifact",
                {"artifact_id": "art_1"},
                "get_memory_artifact_tool",
            ),
            ("memory_list_artifacts", {}, "list_memory_artifacts_tool"),
            (
                "memory_get_artifact_url",
                {"artifact_id": "art_1"},
                "get_memory_artifact_url_tool",
            ),
            (
                "memory_delete_artifact",
                {"artifact_id": "art_1"},
                "delete_memory_artifact_tool",
            ),
        ],
    )
    async def test_parent_memory_tools_resolve_aliases(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        provider_method: str,
    ) -> None:
        memory_id = "01234567-89ab-4def-8123-456789abcdef"
        provider = self._mock_provider(
            {
                "results": [
                    {
                        "id": memory_id,
                        "memory": "Fact",
                        "metadata": {"revision_id": "revision-1"},
                    }
                ]
            }
        )
        aliases = self._aliases(memory_id, native=True)

        result = await handle_memory_tool(
            tool_name,
            {"memory_id": "m1", **arguments},
            provider,
            "agent1",
            "user@test.com",
            aliases,
        )

        assert not result.is_error
        assert getattr(provider, provider_method).await_args.args[0] == memory_id

    @pytest.mark.asyncio()
    async def test_stale_and_unknown_aliases_do_not_reach_provider(self) -> None:
        memory_id = "01234567-89ab-4def-8123-456789abcdef"
        provider = self._mock_provider()
        aliases = self._aliases(memory_id)
        _, delta = aliases.plan_records([{"id": memory_id, "memory": "Changed", "metadata": {}}])
        assert aliases.apply(delta)

        stale = await handle_memory_tool(
            "memory_update",
            {"memory_id": "m1", "content": "x"},
            provider,
            aliases=aliases,
        )
        unknown = await handle_memory_tool(
            "memory_update",
            {"memory_id": "m99", "content": "x"},
            provider,
            aliases=aliases,
        )

        assert stale.is_error and "memory_alias_stale" in stale.output
        assert unknown.is_error and "memory_alias_unknown" in unknown.output
        provider.update_memory_tool.assert_not_awaited()

    @pytest.mark.asyncio()
    @pytest.mark.parametrize(
        ("tool_name", "arguments", "provider_method"),
        [
            ("memory_update", {"content": "new"}, "update_memory_tool"),
            ("memory_delete", {}, "delete_memory_tool"),
            ("memory_save_artifact", {"content": "body"}, "save_memory_artifact_tool"),
            (
                "memory_delete_artifact",
                {"artifact_id": "art_1"},
                "delete_memory_artifact_tool",
            ),
        ],
    )
    async def test_external_revision_change_rejects_alias_mutation(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        provider_method: str,
    ) -> None:
        memory_id = "01234567-89ab-4def-8123-456789abcdef"
        provider = self._mock_provider()
        provider.get_memories_by_ids_tool.return_value = {
            "results": [{"id": memory_id, "memory": "Externally changed", "metadata": {}}]
        }
        aliases = self._aliases(memory_id)

        result = await handle_memory_tool(
            tool_name,
            {"memory_id": "m1", **arguments},
            provider,
            aliases=aliases,
        )

        assert result.is_error
        assert "memory_alias_stale" in result.output
        getattr(provider, provider_method).assert_not_awaited()

    @pytest.mark.asyncio()
    async def test_native_revision_is_verified_and_forwarded_as_precondition(self) -> None:
        memory_id = "01234567-89ab-4def-8123-456789abcdef"
        record = {
            "id": memory_id,
            "memory": "Fact",
            "metadata": {"revision_id": "revision-7"},
        }
        provider = self._mock_provider()
        provider.get_memories_by_ids_tool.return_value = {"results": [record]}
        aliases = MemoryAliasState()
        _, delta = aliases.plan_records([record])
        assert aliases.apply(delta)

        result = await handle_memory_tool(
            "memory_delete",
            {"memory_id": "m1"},
            provider,
            aliases=aliases,
        )

        assert not result.is_error
        assert provider.delete_memory_tool.await_args.kwargs["expected_revision"] == "revision-7"

    @pytest.mark.asyncio()
    async def test_snapshot_alias_mutation_fails_without_atomic_precondition(self) -> None:
        memory_id = "01234567-89ab-4def-8123-456789abcdef"
        provider = self._mock_provider(
            {"results": [{"id": memory_id, "memory": "Fact", "metadata": {}}]}
        )
        aliases = self._aliases(memory_id)

        result = await handle_memory_tool(
            "memory_delete",
            {"memory_id": "m1"},
            provider,
            aliases=aliases,
        )

        assert result.is_error
        assert "memory_alias_precondition_unavailable" in result.output
        provider.delete_memory_tool.assert_not_awaited()

    @pytest.mark.asyncio()
    async def test_nested_memory_references_are_aliased_or_omitted(self) -> None:
        first_id = "01234567-89ab-4def-8123-456789abcdef"
        second_id = "fedcba98-7654-4321-8123-456789abcdef"
        unknown_id = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
        payload = {
            "results": [
                {
                    "id": first_id,
                    "memory": "Fact",
                    "metadata": {
                        "lineage_id": second_id,
                        "revision": 3,
                        "revision_state": "active",
                        "supersedes": second_id,
                        "derived_from": [second_id, unknown_id],
                        "provenance": {
                            "source_memory_id": second_id,
                            "target_memory_id": unknown_id,
                            "related_memory_ids": [second_id, unknown_id],
                            "artifact_id": unknown_id,
                        },
                    },
                },
                {
                    "id": second_id,
                    "memory": "Source",
                    "metadata": {
                        "lineage_id": unknown_id,
                        "revision": 1,
                        "revision_state": "active",
                    },
                },
            ]
        }
        provider = self._mock_provider(payload)

        result = await handle_memory_tool(
            "memory_search",
            {"query": "fact"},
            provider,
            aliases=MemoryAliasState(),
        )

        output = json.loads(result.output)
        metadata = output["results"][0]["metadata"]
        assert metadata["lineage_id"] == "m2"
        assert metadata["revision"] == 3
        assert metadata["revision_state"] == "active"
        assert metadata["supersedes"] == "m2"
        assert metadata["derived_from"] == ["m2"]
        provenance = metadata["provenance"]
        assert provenance["source_memory_id"] == "m2"
        assert "target_memory_id" not in provenance
        assert provenance["related_memory_ids"] == ["m2"]
        assert provenance["artifact_id"] == unknown_id
        assert "lineage_id" not in output["results"][1]["metadata"]
        assert output["results"][1]["metadata"]["revision"] == 1
        assert output["results"][1]["metadata"]["revision_state"] == "active"

    @pytest.mark.asyncio()
    async def test_artifact_url_preserves_signed_url_but_aliases_memory_field(self) -> None:
        memory_id = "01234567-89ab-4def-8123-456789abcdef"
        signed_url = f"https://mnemory.test/api/memories/{memory_id}/artifacts/art_1/raw?token=x"
        provider = self._mock_provider(
            {"memory_id": memory_id, "artifact_id": "art_1", "url": signed_url}
        )
        aliases = self._aliases(memory_id)

        result = await handle_memory_tool(
            "memory_get_artifact_url",
            {"memory_id": "m1", "artifact_id": "art_1"},
            provider,
            aliases=aliases,
        )

        output = json.loads(result.output)
        assert output["memory_id"] == "m1"
        assert output["artifact_id"] == "art_1"
        assert output["url"] == signed_url

    @pytest.mark.asyncio()
    async def test_validation_error_instructs_agent_to_correct_and_retry(self) -> None:
        provider = self._mock_provider()
        request = httpx.Request("POST", "https://mnemory.test/api/memories")
        response = httpx.Response(
            422,
            json={"detail": "Unknown category 'technology'. Valid categories: technical, home"},
            request=request,
        )
        provider.add_memory_tool = AsyncMock(
            side_effect=MnemoryHTTPStatusError(
                httpx.HTTPStatusError(
                    "unprocessable",
                    request=request,
                    response=response,
                )
            )
        )

        result = await handle_memory_tool(
            "memory_add",
            {"content": "test fact", "categories": ["technology"]},
            provider,
            "agent1",
            "user@test.com",
        )

        assert result.is_error
        assert json.loads(result.output) == {
            "error": {
                "code": "memory_validation_error",
                "status_code": 422,
                "detail": "Unknown category 'technology'. Valid categories: technical, home",
                "retry": {
                    "automatic": False,
                    "action": "correct_arguments_then_retry",
                    "guidance": (
                        "Correct the invalid argument values described in detail, then retry the "
                        "same memory tool call."
                    ),
                },
            }
        }


class TestWorkflowToolDefinitions:
    """Test workflow tool definitions."""

    def test_workflow_tools_count(self) -> None:
        from cognis.tools.builtin.workflow import workflow_tools

        defs = workflow_tools()
        names = {tool.name for tool in defs}
        assert len(defs) == len(names)
        assert {
            "write_deliverable",
            "attach_artifact",
            "step_complete",
            "step_request_questions",
            "answer_question",
            "forward_question",
            "request_credential",
            "request_auth_challenge",
            "list_credentials",
            "step_todo_write",
            "step_todo_list",
            "switch_executor",
            "switch_agent_profile",
            "loop_next",
            "loop_stop",
        } == names

    def test_workflow_tool_names(self) -> None:
        from cognis.tools.builtin.workflow import workflow_tools

        names = {t.name for t in workflow_tools()}
        assert {
            "step_complete",
            "step_request_questions",
            "step_todo_write",
            "step_todo_list",
        }.issubset(names)

    def test_all_have_workflow_category(self) -> None:
        from cognis.tools.builtin.workflow import workflow_tools

        for tool in workflow_tools():
            assert tool.category in {"deliverable", "workflow"}
            assert tool.source.type == "builtin"

    def test_step_todo_write_uses_completed_status(self) -> None:
        from cognis.tools.builtin.workflow import STEP_TODO_WRITE_TOOL

        statuses = STEP_TODO_WRITE_TOOL.parameters["properties"]["todos"]["items"]["properties"][
            "status"
        ]["enum"]
        assert statuses == ["pending", "in_progress", "completed", "cancelled"]


class TestStaticToolDefinitionsComplete:
    """Test that static_tool_definitions includes all tool sources."""

    def test_includes_all_sources(self) -> None:
        from cognis.api.runtime_support import static_tool_definitions

        defs = static_tool_definitions()
        categories = {t.category for t in defs}
        assert "system" in categories
        assert "orchestration" in categories
        assert "workflow" in categories
        assert "memory" in categories
        assert "filesystem" in categories
        assert "shell" in categories
        assert "web" in categories

    def test_total_count(self) -> None:
        from cognis.api.runtime_support import static_tool_definitions

        defs = static_tool_definitions()
        assert len(defs) >= 66


class TestToolRouterMemoryClassification:
    """Test that the tool router classifies memory tools correctly."""

    def test_memory_tools_classified(self) -> None:
        from cognis.core.tool_router import ToolRoute, ToolRouter
        from cognis.tools.registry import ToolRegistry

        router = ToolRouter(guardrails=None)
        registry = ToolRegistry()

        assert router.classify("memory_search", registry) == ToolRoute.MEMORY
        assert router.classify("memory_add", registry) == ToolRoute.MEMORY
        assert router.classify("memory_delete", registry) == ToolRoute.MEMORY
        assert router.classify("memory_get_artifact_url", registry) == ToolRoute.MEMORY
        assert router.classify("bash", registry) == ToolRoute.UNKNOWN  # not in registry


class TestAdaptMemoryInstructions:
    """Test MCP-to-Cognis tool name adaptation in instructions."""

    def test_basic_replacements(self) -> None:
        from cognis.core.context import _adapt_memory_instructions

        text = "Use search_memories to find things. Call add_memory to store."
        result = _adapt_memory_instructions(text)
        assert "memory_search" in result
        assert "memory_add" in result
        assert "search_memories" not in result
        assert "add_memory" not in result

    def test_add_memories_before_add_memory(self) -> None:
        """add_memories must be replaced before add_memory to avoid partial match."""
        from cognis.core.context import _adapt_memory_instructions

        text = "Use add_memories for batch and add_memory for single."
        result = _adapt_memory_instructions(text)
        assert "memory_add_batch" in result
        assert "memory_add" in result
        # Ensure add_memories didn't become "memory_add_batch" via partial
        assert "memory_addies" not in result

    def test_get_artifact_url_before_get_artifact(self) -> None:
        """get_artifact_url must be replaced before get_artifact."""
        from cognis.core.context import _adapt_memory_instructions

        text = "Use get_artifact_url for downloads and get_artifact for content."
        result = _adapt_memory_instructions(text)
        assert "memory_get_artifact_url" in result
        assert "memory_get_artifact" in result
        # get_artifact_url should not become "memory_get_artifact_url"
        # via partial match of get_artifact
        assert "memory_get_artifact_url" in result

    def test_nonexistent_tools_annotated(self) -> None:
        from cognis.core.context import _adapt_memory_instructions

        text = "Do NOT call initialize_memory or get_core_memories — already done"
        result = _adapt_memory_instructions(text)
        assert "initialize_memory (not available)" in result
        assert "get_core_memories (not available)" in result

    def test_all_tool_names_replaced(self) -> None:
        from cognis.core.context import _adapt_memory_instructions

        text = (
            "search_memories find_memories ask_memories add_memory add_memories "
            "update_memory delete_memory list_memories list_categories "
            "get_recent_memories save_artifact get_artifact get_artifact_url "
            "list_artifacts delete_artifact"
        )
        result = _adapt_memory_instructions(text)
        assert "memory_search" in result
        assert "memory_find" in result
        assert "memory_ask" in result
        assert "memory_add " in result  # space to distinguish from memory_add_batch
        assert "memory_add_batch" in result
        assert "memory_update" in result
        assert "memory_delete" in result
        assert "memory_list " in result  # space to distinguish from memory_list_artifacts
        assert "memory_categories" in result
        assert "memory_recent" in result
        assert "memory_save_artifact" in result
        assert "memory_get_artifact " in result  # space to distinguish from _url
        assert "memory_get_artifact_url" in result
        assert "memory_list_artifacts" in result
        assert "memory_delete_artifact" in result

    def test_passthrough_no_tool_names(self) -> None:
        from cognis.core.context import _adapt_memory_instructions

        text = "This text has no MCP tool names at all."
        result = _adapt_memory_instructions(text)
        assert result == text

    def test_word_boundary_prevents_partial_match(self) -> None:
        from cognis.core.context import _adapt_memory_instructions

        # "my_add_memory_function" should not be affected
        text = "my_add_memory_function is custom"
        result = _adapt_memory_instructions(text)
        # Word boundary \b matches between \w and \W, but _ is \w,
        # so add_memory inside my_add_memory_function won't match
        # because there's no boundary before 'add' (preceded by '_')
        # Actually \b is between \w and \W. Since _ is \w and the
        # preceding char is also \w, there's no boundary. Good.
        assert "my_add_memory_function" in result
