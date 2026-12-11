"""Embedded (qdrant-client local mode) knowledgebase vector backend."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from cognis.knowledgebase.vector import QdrantVectorBackend, VectorPoint, sparse_vector_from_text

pytest.importorskip("qdrant_client")


def _point_id(name: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"embedded-test:{name}"))


def _point(name: str, dense: list[float], text: str, **payload: object) -> VectorPoint:
    return VectorPoint(
        point_id=_point_id(name),
        vector=dense,
        sparse_vector=sparse_vector_from_text(text),
        payload={"name": name, **payload},
    )


def _backend(path: Path) -> QdrantVectorBackend:
    return QdrantVectorBackend(
        url="http://qdrant.invalid", api_key="", collection="kb_test", path=str(path)
    )


async def _seed(backend: QdrantVectorBackend) -> None:
    await backend.upsert(
        [
            _point("apple", [1, 0, 0], "apple orchard", knowledgebase_id="kb1", tags=["fruit"]),
            _point("zebra", [0, 1, 0], "zebra crossing", knowledgebase_id="kb1", tags=["animal"]),
            _point("pear", [0, 0, 1], "pear tree", knowledgebase_id="kb2", tags=["fruit"]),
        ],
        vector_size=3,
    )


@pytest.mark.asyncio
async def test_embedded_hybrid_search_fuses_dense_and_sparse(tmp_path: Path) -> None:
    backend = _backend(tmp_path / "qdrant")
    try:
        health = await backend.health()
        assert health["ok"] is True
        assert health["mode"] == "embedded"

        await _seed(backend)

        # The dense vector points at "apple"; only "zebra" matches the query text.
        hits = await backend.search(
            [1, 0, 0], limit=3, sparse_vector=sparse_vector_from_text("zebra")
        )
        names = [hit.payload["name"] for hit in hits]
        assert set(names[:2]) == {"apple", "zebra"}
        assert names[2] == "pear"
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_embedded_search_applies_scalar_and_list_payload_filters(tmp_path: Path) -> None:
    backend = _backend(tmp_path / "qdrant")
    try:
        await _seed(backend)
        query = sparse_vector_from_text("apple zebra pear")

        scalar = await backend.search(
            [1, 1, 1], limit=3, sparse_vector=query, filters={"knowledgebase_id": "kb2"}
        )
        assert [hit.payload["name"] for hit in scalar] == ["pear"]

        any_of = await backend.search(
            [1, 1, 1], limit=3, sparse_vector=query, filters={"name": ["apple", "zebra"]}
        )
        assert {hit.payload["name"] for hit in any_of} == {"apple", "zebra"}

        overlap = await backend.search(
            [1, 1, 1], limit=3, sparse_vector=query, filters={"tags": ["fruit"]}
        )
        assert {hit.payload["name"] for hit in overlap} == {"apple", "pear"}
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_embedded_delete_by_ids_and_filter(tmp_path: Path) -> None:
    backend = _backend(tmp_path / "qdrant")
    try:
        await _seed(backend)
        query = sparse_vector_from_text("apple zebra pear")

        await backend.delete(point_ids=[_point_id("apple")])
        await backend.delete(filters={"knowledgebase_id": "kb2"})

        hits = await backend.search([1, 1, 1], limit=3, sparse_vector=query)
        assert [hit.payload["name"] for hit in hits] == ["zebra"]
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_embedded_store_survives_reopen(tmp_path: Path) -> None:
    first = _backend(tmp_path / "qdrant")
    await _seed(first)
    await first.close()

    second = _backend(tmp_path / "qdrant")
    try:
        hits = await second.search(
            [0, 1, 0], limit=1, sparse_vector=sparse_vector_from_text("zebra")
        )
        assert [hit.payload["name"] for hit in hits] == ["zebra"]
    finally:
        await second.close()


@pytest.mark.asyncio
async def test_embedded_store_rejects_a_second_owner(tmp_path: Path) -> None:
    owner = _backend(tmp_path / "qdrant")
    intruder = _backend(tmp_path / "qdrant")
    try:
        assert (await owner.health())["ok"] is True

        health = await intruder.health()

        assert health["ok"] is False
        assert "already accessed by another instance" in health["reason"]
    finally:
        await intruder.close()
        await owner.close()
