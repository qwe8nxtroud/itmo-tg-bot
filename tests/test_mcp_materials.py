"""Проверка поиска по фиксированному корпусу и погодных аргументов."""

import json
from pathlib import Path

import pytest
from mcp import Client

from mcp_server import materials
from mcp_server.errors import ToolFailure
from tests.fakes import build_test_server


def test_actual_queries_retrieve_named_topics():
    path = Path(__file__).resolve().parents[1] / "docs/evaluation/lab3-routing.json"
    cases = json.loads(path.read_text("utf8"))["cases"]
    queries = [item["query"] for item in cases if item["expected_target"] == "knowledge"]
    assert [materials.search(q, 1).matches[0].document_id for q in queries] == [
        "mcp",
        "context",
        "structured",
        "idempotency",
    ]
    assert not materials.search("Найди в учебных материалах что такое фотосинтез").matches
    assert not materials.search("../../.env").matches


def test_broken_corpus_is_distinct_from_empty(tmp_path, monkeypatch):
    path = tmp_path / "fake.json"
    monkeypatch.setattr(materials, "CORPUS", path)
    with pytest.raises(ToolFailure, match="недоступны"):
        materials.catalog()
    path.write_text("[]", "utf8")
    assert materials.catalog().documents == []


async def test_mcp_catalog_search_and_path_rejection():
    server, _ = build_test_server()
    async with Client(server) as client:
        catalog = await client.read_resource("materials://catalog")
        docs = json.loads(catalog.contents[0].text)["documents"]
        assert len(docs) == 6 and all("text" not in d for d in docs)
        found = await client.call_tool("search_materials", {"query": "MCP", "limit": 1})
        assert found.structured_content["matches"][0]["document_id"] == "mcp"
        for args in (
            {"query": "MCP", "path": "../.env"},
            {"query": "MCP", "limit": 6},
            {"query": ""},
        ):
            assert (await client.call_tool("search_materials", args)).is_error
        assert (await client.call_tool("get_weather", {"city": "Казань", "latitude": 55})).is_error
        assert (
            await client.call_tool(
                "get_weather", {"city": "Казань", "latitude": 100, "longitude": 50}
            )
        ).is_error
