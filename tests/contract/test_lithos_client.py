"""Contract tests for LithosClient against a fake Lithos SSE server.

Exercises lazy-connect + reuse semantics (FR-MCP-2) and validates that
``LITHOS_MCP_TRANSPORT`` must be ``sse`` (FR-MCP-1).
"""

from __future__ import annotations

import json
import logging
import socket
import threading
import time
from collections.abc import Generator
from typing import Any

import pytest
import uvicorn
from mcp.server.fastmcp import FastMCP

from influx.errors import ConfigError, LithosError
from influx.feedback import (
    build_negative_examples_block,
    fetch_rejection_titles,
)
from influx.lithos_client import (
    BUILTIN_AGENTS,
    AgentIdentity,
    LithosClient,
    WriteResult,
    write_status,
)
from tests._lithos_bodies import (
    cache_hit_body,
    cache_hit_json,
    duplicate_json,
    read_note_json,
    write_error_json,
    write_ok_json,
)

# ── Fake Lithos SSE server ──────────────────────────────────────────


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeLithosServer:
    """Minimal MCP server exposing a ``lithos_ping`` tool for lifecycle tests."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.port = _find_free_port()
        self._mcp = FastMCP("fake-lithos")
        self._uvicorn_server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        # Queue of override responses for lithos_write (FIFO).
        # When non-empty, the next response is popped and returned
        # instead of the default ``{"status": "created"}``.
        self.write_responses: list[str] = []
        # Queue of override responses for lithos_read (FIFO).
        self.read_responses: list[str] = []
        # Queue of override responses for lithos_cache_lookup (FIFO).
        self.cache_lookup_responses: list[str] = []
        # Queue of override responses for lithos_list (FIFO).
        self.list_responses: list[str] = []
        # LCMA tool response queues (PRD 08).
        self.retrieve_responses: list[str] = []
        self.edge_upsert_responses: list[str] = []
        self.task_create_responses: list[str] = []
        self.task_complete_responses: list[str] = []
        self.task_list_responses: list[str] = []
        self.task_claim_responses: list[str] = []
        self.task_update_responses: list[str] = []
        # Override responses for lithos_agent_register, keyed by agent id.
        self.agent_register_responses: dict[str, str] = {}
        # Ids whose lithos_agent_register raises (an MCP tool error).
        self.agent_register_raise_for: set[str] = set()
        # When True, lithos_retrieve raises to simulate unknown_tool (FR-LCMA-6).
        self.raise_on_retrieve: bool = False
        self._register_tools()

    def _register_tools(self) -> None:
        import json as _json

        calls = self.calls
        write_responses = self.write_responses
        read_responses = self.read_responses
        cache_lookup_responses = self.cache_lookup_responses
        list_responses = self.list_responses
        retrieve_responses = self.retrieve_responses
        edge_upsert_responses = self.edge_upsert_responses
        task_create_responses = self.task_create_responses
        task_complete_responses = self.task_complete_responses
        task_list_responses = self.task_list_responses
        task_claim_responses = self.task_claim_responses
        task_update_responses = self.task_update_responses
        server_self = self  # capture for closures that need mutable flags

        @self._mcp.tool(name="lithos_ping")
        async def lithos_ping() -> str:
            calls.append(("lithos_ping", {}))
            return "pong"

        @self._mcp.tool(name="lithos_agent_register")
        async def lithos_agent_register(
            id: str = "", name: str = "", type: str = ""
        ) -> str:
            calls.append(
                (
                    "lithos_agent_register",
                    {"id": id, "name": name, "type": type},
                )
            )
            if id in server_self.agent_register_raise_for:
                raise RuntimeError(f"register failed for {id}")
            return server_self.agent_register_responses.get(id, '{"registered": true}')

        @self._mcp.tool(name="lithos_cache_lookup")
        async def lithos_cache_lookup(query: str = "", source_url: str = "") -> str:
            calls.append(
                ("lithos_cache_lookup", {"query": query, "source_url": source_url})
            )
            if cache_lookup_responses:
                return cache_lookup_responses.pop(0)
            return '{"hit": false, "stale_exists": false}'

        @self._mcp.tool(name="lithos_write")
        async def lithos_write(
            title: str = "",
            content: str = "",
            agent: str = "",
            path: str = "",
            source_url: str = "",
            tags: list[str] | None = None,
            confidence: float = 0.0,
            note_type: str = "",
            namespace: str = "",
            expires_at: str | None = None,
            id: str | None = None,
            expected_version: int | None = None,
        ) -> str:
            calls.append(
                (
                    "lithos_write",
                    {
                        "title": title,
                        "content": content,
                        "agent": agent,
                        "path": path,
                        "source_url": source_url,
                        "tags": tags or [],
                        "confidence": confidence,
                        "note_type": note_type,
                        "namespace": namespace,
                        "expires_at": expires_at,
                        "id": id,
                        "expected_version": expected_version,
                    },
                )
            )
            if write_responses:
                return write_responses.pop(0)
            # Real Lithos always returns the written note's ``id``.
            return write_ok_json(f"note-auto-{len(calls)}")

        @self._mcp.tool(name="lithos_read")
        async def lithos_read(id: str = "") -> str:
            calls.append(("lithos_read", {"id": id}))
            if read_responses:
                return read_responses.pop(0)
            return '{"id": "", "content": "", "tags": [], "version": 1}'

        @self._mcp.tool(name="lithos_delete")
        async def lithos_delete(id: str = "", agent: str = "") -> str:
            calls.append(("lithos_delete", {"id": id, "agent": agent}))
            return '{"status": "deleted"}'

        @self._mcp.tool(name="lithos_list")
        async def lithos_list(
            tags: list[str] | None = None,
            limit: int | None = None,
            order_by: str | None = None,
            order: str | None = None,
        ) -> str:
            calls.append(
                (
                    "lithos_list",
                    {
                        "tags": tags or [],
                        "limit": limit,
                        "order_by": order_by,
                        "order": order,
                    },
                )
            )
            import json

            if list_responses:
                return list_responses.pop(0)
            # Default: return items matching tags for test purposes.
            if tags and any(t.startswith("arxiv-id:") for t in tags):
                return json.dumps(
                    {
                        "items": [
                            {
                                "id": "note-001",
                                "title": "Attention Is All You Need",
                                "tags": tags,
                            }
                        ]
                    }
                )
            return json.dumps({"items": []})

        # ── LCMA tools (PRD 08) ──────────────────────────────────────

        @self._mcp.tool(name="lithos_retrieve")
        async def lithos_retrieve(
            query: str = "",
            limit: int = 5,
            agent_id: str = "",
            task_id: str = "",
            tags: list[str] | None = None,
        ) -> str:
            calls.append(
                (
                    "lithos_retrieve",
                    {
                        "query": query,
                        "limit": limit,
                        "agent_id": agent_id,
                        "task_id": task_id,
                        "tags": tags or [],
                    },
                )
            )
            if server_self.raise_on_retrieve:
                raise ValueError("unknown tool: lithos_retrieve")
            if retrieve_responses:
                return retrieve_responses.pop(0)
            return _json.dumps({"results": []})

        @self._mcp.tool(name="lithos_edge_upsert")
        async def lithos_edge_upsert(
            from_id: str = "",
            to_id: str = "",
            type: str = "",
            weight: float = 0.0,
            namespace: str = "",
            provenance_actor: str | None = None,
            provenance_type: str | None = None,
            evidence: dict[str, Any] | None = None,
            conflict_state: str | None = None,
        ) -> str:
            calls.append(
                (
                    "lithos_edge_upsert",
                    {
                        "from_id": from_id,
                        "to_id": to_id,
                        "type": type,
                        "weight": weight,
                        "namespace": namespace,
                        "provenance_actor": provenance_actor,
                        "provenance_type": provenance_type,
                        "evidence": evidence,
                        "conflict_state": conflict_state,
                    },
                )
            )
            if edge_upsert_responses:
                return edge_upsert_responses.pop(0)
            return _json.dumps({"status": "ok"})

        @self._mcp.tool(name="lithos_task_create")
        async def lithos_task_create(
            title: str = "",
            agent: str = "",
            tags: list[str] | None = None,
        ) -> str:
            calls.append(
                (
                    "lithos_task_create",
                    {"title": title, "agent": agent, "tags": tags or []},
                )
            )
            if task_create_responses:
                return task_create_responses.pop(0)
            return _json.dumps({"task_id": "task-001"})

        @self._mcp.tool(name="lithos_task_complete")
        async def lithos_task_complete(
            task_id: str = "",
            agent: str = "",
            outcome: str | None = None,
            # Mirrors the real Lithos signature so tests can assert Influx
            # never sends it (Lithos drops it without a retrieve receipt).
            cited_nodes: list[str] | None = None,
        ) -> str:
            calls.append(
                (
                    "lithos_task_complete",
                    {
                        "task_id": task_id,
                        "agent": agent,
                        "outcome": outcome,
                        "cited_nodes": cited_nodes,
                    },
                )
            )
            if task_complete_responses:
                return task_complete_responses.pop(0)
            return _json.dumps({"status": "completed"})

        @self._mcp.tool(name="lithos_task_list")
        async def lithos_task_list(
            agent: str | None = None,
            status: str | None = None,
            tags: list[str] | None = None,
        ) -> str:
            calls.append(
                (
                    "lithos_task_list",
                    {"agent": agent, "status": status, "tags": tags or []},
                )
            )
            if task_list_responses:
                return task_list_responses.pop(0)
            return _json.dumps({"tasks": []})

        @self._mcp.tool(name="lithos_task_claim")
        async def lithos_task_claim(
            task_id: str = "",
            aspect: str = "",
            agent: str = "",
            ttl_minutes: int = 60,
        ) -> str:
            calls.append(
                (
                    "lithos_task_claim",
                    {"task_id": task_id, "aspect": aspect, "agent": agent},
                )
            )
            if task_claim_responses:
                return task_claim_responses.pop(0)
            return _json.dumps({"success": True, "expires_at": "2099-01-01T00:00:00Z"})

        @self._mcp.tool(name="lithos_task_release")
        async def lithos_task_release(
            task_id: str = "",
            aspect: str = "",
            agent: str = "",
        ) -> str:
            calls.append(
                (
                    "lithos_task_release",
                    {"task_id": task_id, "aspect": aspect, "agent": agent},
                )
            )
            return _json.dumps({"success": True, "task_id": task_id, "title": ""})

        @self._mcp.tool(name="lithos_task_update")
        async def lithos_task_update(
            task_id: str = "",
            agent: str = "",
            metadata: dict[str, Any] | None = None,
        ) -> str:
            calls.append(
                (
                    "lithos_task_update",
                    {"task_id": task_id, "agent": agent, "metadata": metadata or {}},
                )
            )
            if task_update_responses:
                return task_update_responses.pop(0)
            return _json.dumps({"success": True, "message": "updated"})

    def start(self) -> None:
        app = self._mcp.sse_app()
        config = uvicorn.Config(
            app,
            host="127.0.0.1",
            port=self.port,
            log_level="warning",
        )
        self._uvicorn_server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._uvicorn_server.run, daemon=True)
        self._thread.start()
        # Wait until the server is accepting connections.
        self._wait_for_ready()

    def _wait_for_ready(self, timeout: float = 10.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.5):
                    return
            except OSError:
                time.sleep(0.05)
        raise RuntimeError(f"Fake Lithos server did not start within {timeout}s")

    def stop(self) -> None:
        if self._uvicorn_server is not None:
            self._uvicorn_server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=5)


@pytest.fixture(scope="module")
def fake_lithos_server() -> Generator[FakeLithosServer, None, None]:
    """Start a fake Lithos SSE server for the test module."""
    server = FakeLithosServer()
    server.start()
    yield server
    server.stop()


@pytest.fixture
def fake_lithos_url(fake_lithos_server: FakeLithosServer) -> str:
    return f"http://127.0.0.1:{fake_lithos_server.port}/sse"


@pytest.fixture
def clear_fake_calls(fake_lithos_server: FakeLithosServer) -> None:
    """Clear recorded calls and response overrides before each test."""
    fake_lithos_server.calls.clear()
    fake_lithos_server.write_responses.clear()
    fake_lithos_server.read_responses.clear()
    fake_lithos_server.cache_lookup_responses.clear()
    fake_lithos_server.list_responses.clear()
    fake_lithos_server.agent_register_responses.clear()
    fake_lithos_server.agent_register_raise_for.clear()


# ── Construction validation ─────────────────────────────────────────


class TestConstructionValidation:
    """LithosClient validates transport and URL at construction time."""

    def test_rejects_non_sse_transport(self) -> None:
        with pytest.raises(ConfigError, match="only 'sse' is supported"):
            LithosClient(url="http://localhost:1234/sse", transport="stdio")

    def test_rejects_empty_url(self) -> None:
        with pytest.raises(ConfigError, match="LITHOS_URL is required"):
            LithosClient(url="", transport="sse")

    def test_accepts_sse_transport(self) -> None:
        client = LithosClient(url="http://localhost:1234/sse", transport="sse")
        assert not client.connected


# ── Connection lifecycle ────────────────────────────────────────────


class TestConnectionLifecycle:
    """Lazy-connect + reuse semantics (FR-MCP-2)."""

    async def test_not_connected_at_construction(self, fake_lithos_url: str) -> None:
        client = LithosClient(url=fake_lithos_url)
        assert not client.connected
        await client.close()

    async def test_connects_on_first_tool_call(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        client = LithosClient(url=fake_lithos_url)
        try:
            assert not client.connected
            await client.call_tool("lithos_ping")
            assert client.connected
            # agent_register fires on connect (once per id), then our ping.
            n = len(BUILTIN_AGENTS)
            assert len(fake_lithos_server.calls) == n + 1
            assert {c[0] for c in fake_lithos_server.calls[:n]} == {
                "lithos_agent_register"
            }
            assert fake_lithos_server.calls[n][0] == "lithos_ping"
        finally:
            await client.close()

    async def test_reuses_connection_across_calls(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        client = LithosClient(url=fake_lithos_url)
        try:
            # First call establishes connection (agent_register + ping).
            await client.call_tool("lithos_ping")
            assert client.connected

            # Capture the session identity after first connect.
            session_after_first = client._session  # noqa: SLF001

            # Second call reuses the same session (no reconnect).
            await client.call_tool("lithos_ping")
            assert client._session is session_after_first  # noqa: SLF001
            # One agent_register per id + 2 × ping.
            assert len(fake_lithos_server.calls) == len(BUILTIN_AGENTS) + 2
        finally:
            await client.close()

    async def test_close_disconnects(
        self, fake_lithos_url: str, clear_fake_calls: None
    ) -> None:
        client = LithosClient(url=fake_lithos_url)
        await client.call_tool("lithos_ping")
        assert client.connected
        await client.close()
        assert not client.connected


# ── Agent registration (FR-MCP-8, AC-05-G) ────────────────────────


# Every id Influx writes under, ``provenance_actor`` on edges included:
# Lithos refuses writes by unregistered ids (``agent_not_registered``).
_EXPECTED_REGISTER_PAYLOADS = [
    {"id": "influx", "name": "Influx Pipeline", "type": "ingestion-pipeline"},
    {
        "id": "influx-lcma-retrieve",
        "name": "Influx LCMA related_to edges",
        "type": "ingestion-pipeline",
    },
    {
        "id": "influx-tier3-builds-on",
        "name": "Influx Tier 3 builds_on edges",
        "type": "ingestion-pipeline",
    },
]


def _register_payloads(server: FakeLithosServer) -> list[dict[str, Any]]:
    return [c[1] for c in server.calls if c[0] == "lithos_agent_register"]


class TestAgentRegister:
    """``lithos_agent_register`` fires on connect and on reconnect."""

    async def test_register_on_first_tool_call(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """First tool-call registers every built-in id once, with name and type."""
        client = LithosClient(url=fake_lithos_url)
        try:
            await client.call_tool("lithos_ping")

            assert _register_payloads(fake_lithos_server) == _EXPECTED_REGISTER_PAYLOADS
        finally:
            await client.close()

    async def test_registers_extra_agents_after_builtin_ones(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """A caller's own id (the inbox's ``agent_id``) is registered too."""
        client = LithosClient(
            url=fake_lithos_url,
            extra_agents=(AgentIdentity("influx-inbox", "Influx Inbox"),),
        )
        try:
            await client.call_tool("lithos_ping")

            assert _register_payloads(fake_lithos_server) == [
                *_EXPECTED_REGISTER_PAYLOADS,
                {
                    "id": "influx-inbox",
                    "name": "Influx Inbox",
                    "type": "ingestion-pipeline",
                },
            ]
        finally:
            await client.close()

    async def test_extra_agent_repeating_a_builtin_id_registers_once(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        client = LithosClient(
            url=fake_lithos_url,
            extra_agents=(AgentIdentity("influx", "Something else"),),
        )
        try:
            await client.call_tool("lithos_ping")

            assert _register_payloads(fake_lithos_server) == _EXPECTED_REGISTER_PAYLOADS
        finally:
            await client.close()

    async def test_refused_registration_is_logged_and_connection_kept(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Lithos refusing one id (e.g. ``agent_id_case_mismatch``) must not
        cut the connection; the refusal is logged with its code and message."""
        fake_lithos_server.agent_register_responses["influx-lcma-retrieve"] = (
            '{"status": "error", "code": "agent_id_case_mismatch", '
            '"message": "use \'Influx-LCMA-Retrieve\'"}'
        )
        client = LithosClient(url=fake_lithos_url)
        try:
            with caplog.at_level(logging.WARNING, logger="influx.lithos_client"):
                await client.call_tool("lithos_ping")

            assert client.connected
            assert len(_register_payloads(fake_lithos_server)) == len(BUILTIN_AGENTS)
            refusals = [
                r for r in caplog.records if "refused agent registration" in r.message
            ]
            assert len(refusals) == 1
            assert "influx-lcma-retrieve" in refusals[0].message
            assert "agent_id_case_mismatch" in refusals[0].message
        finally:
            await client.close()

    async def test_register_tool_error_is_logged_as_a_refusal(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A tool error on one id is reported like an envelope refusal and
        the remaining ids are still registered."""
        fake_lithos_server.agent_register_raise_for.add("influx")
        client = LithosClient(url=fake_lithos_url)
        try:
            with caplog.at_level(logging.WARNING, logger="influx.lithos_client"):
                await client.call_tool("lithos_ping")

            assert client.connected
            assert len(_register_payloads(fake_lithos_server)) == len(BUILTIN_AGENTS)
            refusals = [
                r for r in caplog.records if "refused agent registration" in r.message
            ]
            assert [r.message.split(":")[0] for r in refusals] == [
                "Lithos refused agent registration id=influx"
            ]
        finally:
            await client.close()

    async def test_no_register_before_tool_call(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """No agent_register call is sent before any tool-call use."""
        client = LithosClient(url=fake_lithos_url)
        try:
            # Client constructed but no tool call yet.
            assert not client.connected
            register_calls = [
                c for c in fake_lithos_server.calls if c[0] == "lithos_agent_register"
            ]
            assert len(register_calls) == 0
        finally:
            await client.close()

    async def test_register_again_after_reconnect(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """SSE drop + reconnect registers every id again (a reset Lithos may
        have lost them)."""
        client = LithosClient(url=fake_lithos_url)
        try:
            await client.call_tool("lithos_ping")
            assert _register_payloads(fake_lithos_server) == _EXPECTED_REGISTER_PAYLOADS

            # Simulate SSE drop + reconnect.
            await client.reconnect()

            assert _register_payloads(fake_lithos_server) == [
                *_EXPECTED_REGISTER_PAYLOADS,
                *_EXPECTED_REGISTER_PAYLOADS,
            ]
        finally:
            await client.close()


# ── Cache lookup chokepoint (FR-MCP-3, AC-05-A) ───────────────────


class TestCacheLookupChokepoint:
    """``cache_lookup`` enforces both query and source_url (AC-05-A)."""

    async def test_empty_query_raises_before_rpc(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """Empty string query raises LithosError; zero RPCs sent."""
        client = LithosClient(url=fake_lithos_url)
        try:
            with pytest.raises(LithosError, match="missing_lookup_arg"):
                await client.cache_lookup(query="", source_url="https://x")
            # No connection was made, so zero calls total.
            lookup_calls = [
                c for c in fake_lithos_server.calls if c[0] == "lithos_cache_lookup"
            ]
            assert len(lookup_calls) == 0
        finally:
            await client.close()

    async def test_none_query_raises_before_rpc(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """None query raises LithosError; zero RPCs sent."""
        client = LithosClient(url=fake_lithos_url)
        try:
            with pytest.raises(LithosError, match="missing_lookup_arg"):
                await client.cache_lookup(query=None, source_url="https://x")
            lookup_calls = [
                c for c in fake_lithos_server.calls if c[0] == "lithos_cache_lookup"
            ]
            assert len(lookup_calls) == 0
        finally:
            await client.close()

    async def test_empty_source_url_raises_before_rpc(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """Empty source_url raises LithosError; zero RPCs sent."""
        client = LithosClient(url=fake_lithos_url)
        try:
            with pytest.raises(LithosError, match="missing_lookup_arg"):
                await client.cache_lookup(query="some query", source_url="")
            lookup_calls = [
                c for c in fake_lithos_server.calls if c[0] == "lithos_cache_lookup"
            ]
            assert len(lookup_calls) == 0
        finally:
            await client.close()

    async def test_none_source_url_raises_before_rpc(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """None source_url raises LithosError; zero RPCs sent."""
        client = LithosClient(url=fake_lithos_url)
        try:
            with pytest.raises(LithosError, match="missing_lookup_arg"):
                await client.cache_lookup(query="some query", source_url=None)
            lookup_calls = [
                c for c in fake_lithos_server.calls if c[0] == "lithos_cache_lookup"
            ]
            assert len(lookup_calls) == 0
        finally:
            await client.close()

    async def test_happy_path_reaches_server(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """Well-formed cache_lookup reaches server; response forwarded."""
        client = LithosClient(url=fake_lithos_url)
        try:
            result = await client.cache_lookup(
                query="Attention Is All You Need",
                source_url="https://arxiv.org/abs/1706.03762",
            )
            # The wrapper forwards the Lithos response unchanged.
            assert result is not None
            # Verify the fake server received the correct arguments.
            lookup_calls = [
                c for c in fake_lithos_server.calls if c[0] == "lithos_cache_lookup"
            ]
            assert len(lookup_calls) == 1
            assert lookup_calls[0][1] == {
                "query": "Attention Is All You Need",
                "source_url": "https://arxiv.org/abs/1706.03762",
            }
            # Response content should contain the fake server's response.
            assert len(result.content) > 0
            text_content = result.content[0]
            assert text_content.type == "text"
            assert "hit" in text_content.text  # type: ignore[union-attr]
        finally:
            await client.close()

    async def test_semantic_neighbour_hit_becomes_miss(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Lithos e4300784: a hit Lithos did not match by URL is a miss.

        A Lithos older than d0392561 sends no ``match`` and falls back to a
        threshold-0.0 semantic search when its source_url index misses,
        reporting the nearest note as a hit.
        """
        import logging

        fake_lithos_server.cache_lookup_responses.append(
            cache_hit_json(
                "https://scazlab.yale.edu/to-help-or-not",
                note_id="8c0a21ae",
                title="To Help or Not to Help?",
                match=None,
            )
        )
        incoming = "https://www.frontiersin.org/articles/10.3389/frobt.2026.1938840"
        client = LithosClient(url=fake_lithos_url)
        try:
            with caplog.at_level(logging.WARNING, logger="influx.lithos_client"):
                body = await client.cache_lookup_for_item_body(
                    title="Robots that help", source_url=incoming
                )
        finally:
            await client.close()

        assert body["hit"] is False
        assert body["document"] is None
        assert body["ignored_neighbour"]["id"] == "8c0a21ae"
        assert "cache_lookup hit ignored" in caplog.text
        assert "match=None" in caplog.text
        assert "reason=not_source_url_match" in caplog.text
        assert "8c0a21ae" in caplog.text

    async def test_same_source_hit_kept(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """A hit whose document carries the requested URL stays a hit."""
        url = "https://arxiv.org/abs/2610.00710"
        fake_lithos_server.cache_lookup_responses.append(
            cache_hit_json(url, note_id="n-1")
        )
        client = LithosClient(url=fake_lithos_url)
        try:
            body = await client.cache_lookup_for_item_body(
                title="ReLiveGym", source_url=url
            )
        finally:
            await client.close()

        assert body == cache_hit_body(url, note_id="n-1")


# ── Source-URL cache lookup chokepoint (#128) ─────────────────────


class TestCacheLookupByUrlBody:
    """``cache_lookup_by_url_body`` is the canonical URL-only chokepoint (#128)."""

    async def test_empty_source_url_raises_before_rpc(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """Empty source_url raises LithosError; zero RPCs sent."""
        client = LithosClient(url=fake_lithos_url)
        try:
            with pytest.raises(LithosError, match="missing_lookup_arg"):
                await client.cache_lookup_by_url_body(source_url="")
            lookup_calls = [
                c for c in fake_lithos_server.calls if c[0] == "lithos_cache_lookup"
            ]
            assert len(lookup_calls) == 0
        finally:
            await client.close()

    async def test_sends_url_as_both_query_and_source_url(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """The URL is forwarded as both query and source_url for exact match."""
        client = LithosClient(url=fake_lithos_url)
        try:
            url = "https://arxiv.org/abs/1706.03762"
            fake_lithos_server.cache_lookup_responses.append(cache_hit_json(url))
            body = await client.cache_lookup_by_url_body(source_url=url)
            assert body == cache_hit_body(url)
            lookup_calls = [
                c for c in fake_lithos_server.calls if c[0] == "lithos_cache_lookup"
            ]
            assert len(lookup_calls) == 1
            assert lookup_calls[0][1] == {"query": url, "source_url": url}
        finally:
            await client.close()

    async def test_semantic_neighbour_hit_becomes_miss(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """An older Lithos answers ``query=source_url`` semantically (e4300784)."""
        fake_lithos_server.cache_lookup_responses.append(
            cache_hit_json(
                "https://example.com/mars-curiosity-rover", note_id="m-1", match=None
            )
        )
        client = LithosClient(url=fake_lithos_url)
        try:
            body = await client.cache_lookup_by_url_body(
                source_url="https://towardsdatascience.com/robot-curiosity"
            )
        finally:
            await client.close()

        assert body["hit"] is False
        assert body["ignored_neighbour"]["id"] == "m-1"

    async def test_decodes_miss_body_unchanged(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """A miss response is decoded verbatim (no hit-only filtering)."""
        client = LithosClient(url=fake_lithos_url)
        try:
            body = await client.cache_lookup_by_url_body(
                source_url="https://example.com/missing"
            )
            assert body == {"hit": False, "stale_exists": False}
        finally:
            await client.close()


# ── List wrapper (FR-MCP-5) ────────────────────────────────────────


class TestListNotes:
    """``list_notes`` invokes ``lithos_list`` and forwards response."""

    async def test_happy_path_with_tags(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """List call with tags reaches server; items envelope returned."""
        client = LithosClient(url=fake_lithos_url)
        try:
            result = await client.list_notes(
                tags=["arxiv-id:2601.12345"],
            )
            # Verify the fake server received the call.
            list_calls = [c for c in fake_lithos_server.calls if c[0] == "lithos_list"]
            assert len(list_calls) == 1
            assert list_calls[0][1]["tags"] == ["arxiv-id:2601.12345"]

            # Response content should contain the items envelope.
            assert len(result.content) > 0
            text = result.content[0]
            assert text.type == "text"
            import json

            body = json.loads(text.text)  # type: ignore[union-attr]
            assert "items" in body
            assert len(body["items"]) == 1
            assert body["items"][0]["title"] == "Attention Is All You Need"
        finally:
            await client.close()

    async def test_empty_result_propagated(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """Empty list response is propagated (not None or error)."""
        client = LithosClient(url=fake_lithos_url)
        try:
            result = await client.list_notes(
                tags=["nonexistent-tag:xyz"],
            )
            # Verify server received the call.
            list_calls = [c for c in fake_lithos_server.calls if c[0] == "lithos_list"]
            assert len(list_calls) == 1

            # Response should be an empty items list, not None.
            assert result is not None
            assert len(result.content) > 0
            text = result.content[0]
            assert text.type == "text"
            import json

            body = json.loads(text.text)  # type: ignore[union-attr]
            assert body == {"items": []}
        finally:
            await client.close()

    async def test_limit_forwarded(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """Limit parameter is forwarded to the server."""
        client = LithosClient(url=fake_lithos_url)
        try:
            await client.list_notes(tags=["arxiv-id:2601.12345"], limit=5)
            list_calls = [c for c in fake_lithos_server.calls if c[0] == "lithos_list"]
            assert len(list_calls) == 1
            assert list_calls[0][1]["limit"] == 5
        finally:
            await client.close()

    async def test_order_by_and_order_not_forwarded_to_current_lithos(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """Ordering args are accepted but not sent to current Lithos."""
        client = LithosClient(url=fake_lithos_url)
        try:
            await client.list_notes(
                tags=["influx:repair-needed", "profile:ai-robotics"],
                limit=100,
                order_by="updated_at",
                order="asc",
            )
            list_calls = [c for c in fake_lithos_server.calls if c[0] == "lithos_list"]
            assert len(list_calls) == 1
            assert list_calls[0][1]["tags"] == [
                "influx:repair-needed",
                "profile:ai-robotics",
            ]
            assert list_calls[0][1]["limit"] == 100
            assert list_calls[0][1]["order_by"] is None
            assert list_calls[0][1]["order"] is None
        finally:
            await client.close()

    async def test_order_by_omitted_when_none(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """order_by and order are not sent when None (backward compat)."""
        client = LithosClient(url=fake_lithos_url)
        try:
            await client.list_notes(tags=["some-tag"])
            list_calls = [c for c in fake_lithos_server.calls if c[0] == "lithos_list"]
            assert len(list_calls) == 1
            assert list_calls[0][1]["order_by"] is None
            assert list_calls[0][1]["order"] is None
        finally:
            await client.close()


# ── Write wrapper (FR-MCP-6) ──────────────────────────────────────


class TestWriteNote:
    """``write_note`` invokes ``lithos_write`` with FR-MCP-6 fields."""

    async def test_happy_path_arxiv_item(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """Sample arXiv write reaches server with documented field set."""
        client = LithosClient(url=fake_lithos_url)
        try:
            result = await client.write_note(
                title="Attention Is All You Need",
                content="# Summary\nTransformer architecture paper.",
                agent="influx",
                path="papers/arxiv/2026/03",
                source_url="https://arxiv.org/abs/1706.03762",
                tags=[
                    "profile:ml-research",
                    "arxiv-id:1706.03762",
                    "source:arxiv",
                ],
                confidence=0.9,
                note_type="summary",
                namespace="influx",
            )

            # Verify the fake server received the call.
            write_calls = [
                c for c in fake_lithos_server.calls if c[0] == "lithos_write"
            ]
            assert len(write_calls) == 1
            payload = write_calls[0][1]
            assert payload["title"] == "Attention Is All You Need"
            assert payload["content"] == ("# Summary\nTransformer architecture paper.")
            assert payload["agent"] == "influx"
            assert payload["path"] == "papers/arxiv/2026/03"
            assert payload["source_url"] == ("https://arxiv.org/abs/1706.03762")
            assert payload["tags"] == [
                "profile:ml-research",
                "arxiv-id:1706.03762",
                "source:arxiv",
            ]
            assert payload["confidence"] == 0.9
            assert payload["note_type"] == "summary"
            assert payload["namespace"] == "influx"
            assert payload["expires_at"] is None

            # WriteResult surfaces the status for caller counters.
            assert result.status == "created"
            assert result.source_url == ("https://arxiv.org/abs/1706.03762")
        finally:
            await client.close()

    async def test_expires_at_forwarded(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """Optional expires_at is forwarded when provided."""
        client = LithosClient(url=fake_lithos_url)
        try:
            await client.write_note(
                title="Repair note",
                content="# Summary\nNeeds repair.",
                path="papers/arxiv/2026/03",
                source_url="https://arxiv.org/abs/2601.99999",
                tags=["influx:repair-needed"],
                confidence=0.5,
                expires_at="2026-04-30T00:00:00Z",
            )

            write_calls = [
                c for c in fake_lithos_server.calls if c[0] == "lithos_write"
            ]
            assert len(write_calls) == 1
            assert write_calls[0][1]["expires_at"] == ("2026-04-30T00:00:00Z")
        finally:
            await client.close()

    async def test_expires_at_omitted_when_none(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """expires_at is not sent when None (normal writes)."""
        client = LithosClient(url=fake_lithos_url)
        try:
            await client.write_note(
                title="Normal note",
                content="# Summary\nContent.",
                path="papers/arxiv/2026/03",
                source_url="https://arxiv.org/abs/2601.00001",
                tags=["profile:ml-research"],
                confidence=0.8,
            )

            write_calls = [
                c for c in fake_lithos_server.calls if c[0] == "lithos_write"
            ]
            assert len(write_calls) == 1
            # expires_at is None in the recorded payload because
            # the wrapper did not include it in the tool call args.
            assert write_calls[0][1]["expires_at"] is None
        finally:
            await client.close()


# ── Write envelopes — duplicate & invalid_input (FR-MCP-7) ────────


class TestWriteEnvelopeDuplicate:
    """``duplicate`` naming no note is treated as hit (AC-05-C).

    With ``duplicate_of`` it is a multi-profile merge instead — see
    :class:`TestWriteEnvelopeDuplicateMerge`.
    """

    async def test_duplicate_treated_as_hit(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """duplicate: no error, status surfaces for dedup_skipped."""
        fake_lithos_server.write_responses.append('{"status": "duplicate"}')
        client = LithosClient(url=fake_lithos_url)
        try:
            result = await client.write_note(
                title="Already exists",
                content="# Summary\nContent.",
                path="papers/arxiv/2026/03",
                source_url="https://arxiv.org/abs/2601.00001",
                tags=["profile:ml-research"],
                confidence=0.8,
            )
            assert result.status == "duplicate"
            assert result.source_url == ("https://arxiv.org/abs/2601.00001")
        finally:
            await client.close()

    async def test_duplicate_no_second_write(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """duplicate: exactly one lithos_write call, no retry."""
        fake_lithos_server.write_responses.append('{"status": "duplicate"}')
        client = LithosClient(url=fake_lithos_url)
        try:
            await client.write_note(
                title="Dup item",
                content="# Summary\nContent.",
                path="papers/arxiv/2026/03",
                source_url="https://arxiv.org/abs/2601.00002",
                tags=["profile:ml-research"],
                confidence=0.8,
            )
            write_calls = [
                c for c in fake_lithos_server.calls if c[0] == "lithos_write"
            ]
            assert len(write_calls) == 1
        finally:
            await client.close()

    async def test_duplicate_dedup_skipped_countable(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """Caller can count dedup_skipped via result.status."""
        fake_lithos_server.write_responses.append('{"status": "duplicate"}')
        client = LithosClient(url=fake_lithos_url)
        try:
            result = await client.write_note(
                title="Counted dup",
                content="# Summary\nContent.",
                path="papers/arxiv/2026/03",
                source_url="https://arxiv.org/abs/2601.00003",
                tags=["profile:ml-research"],
                confidence=0.8,
            )
            # Caller increments dedup_skipped based on status.
            dedup_skipped = 0
            if result.status == "duplicate":
                dedup_skipped += 1
            assert dedup_skipped == 1
        finally:
            await client.close()


class TestWriteEnvelopeSuccessId:
    """Lithos names the written note's id ``id`` (lithos task 9fb58e10).

    Influx read ``note_id``, which Lithos never sends, so every
    ``WriteResult.note_id`` was empty and LCMA wrote edges with
    ``from_id=""``.
    """

    @pytest.mark.parametrize("status", ["created", "updated"])
    async def test_note_id_read_from_id(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
        status: str,
    ) -> None:
        fake_lithos_server.write_responses.append(
            write_ok_json("note-abc", status=status)
        )
        client = LithosClient(url=fake_lithos_url)
        try:
            result = await client.write_note(
                title="Good item",
                content="# Summary\nContent.",
                path="papers/arxiv/2026/03",
                source_url="https://arxiv.org/abs/2601.00010",
                tags=["profile:ml-research"],
                confidence=0.8,
            )
        finally:
            await client.close()

        assert result.status == status
        assert result.note_id == "note-abc"


class TestWriteStatus:
    """``write_status`` folds Lithos's error-envelope codes into one status."""

    @pytest.mark.parametrize("code", ["invalid_input", "content_too_large"])
    def test_error_envelope_code_becomes_status(self, code: str) -> None:
        assert write_status(json.loads(write_error_json(code, "why"))) == code

    def test_other_error_codes_stay_error(self) -> None:
        body = json.loads(write_error_json("internal_error", "boom"))
        assert write_status(body) == "error"

    @pytest.mark.parametrize(
        "status",
        ["created", "updated", "duplicate", "slug_collision", "version_conflict"],
    )
    def test_top_level_status_passes_through(self, status: str) -> None:
        assert write_status({"status": status}) == status

    def test_missing_status_is_empty(self) -> None:
        assert write_status({}) == ""


class TestEdgeUpsertEndpoints:
    """An edge needs both ends; an empty id is rejected before any RPC."""

    @pytest.mark.parametrize(
        ("from_id", "to_id"), [("", "note-b"), ("note-a", ""), ("", "")]
    )
    async def test_empty_endpoint_raises_before_rpc(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
        from_id: str,
        to_id: str,
    ) -> None:
        client = LithosClient(url=fake_lithos_url)
        try:
            with pytest.raises(LithosError, match="missing_edge_endpoint"):
                await client.edge_upsert(
                    from_id=from_id, to_id=to_id, type="builds_on", weight=1.0
                )
        finally:
            await client.close()

        edge_calls = [
            c for c in fake_lithos_server.calls if c[0] == "lithos_edge_upsert"
        ]
        assert edge_calls == []


class TestWriteEnvelopeInvalidInput:
    """``invalid_input`` envelope: logged + skipped (FR-MCP-7)."""

    async def test_invalid_input_returns_skip_status(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """invalid_input: no exception, status='invalid_input'."""
        fake_lithos_server.write_responses.append(
            write_error_json("invalid_input", "bad payload")
        )
        client = LithosClient(url=fake_lithos_url)
        try:
            result = await client.write_note(
                title="Bad item",
                content="# Summary\nContent.",
                path="papers/arxiv/2026/03",
                source_url="https://arxiv.org/abs/2601.00004",
                tags=["profile:ml-research"],
                confidence=0.8,
            )
            assert result.status == "invalid_input"
            assert result.detail == "bad payload"
            assert result.source_url == ("https://arxiv.org/abs/2601.00004")
        finally:
            await client.close()

    async def test_invalid_input_logged(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """invalid_input: source_url and reason are logged."""
        import logging

        fake_lithos_server.write_responses.append(
            write_error_json("invalid_input", "missing field")
        )
        client = LithosClient(url=fake_lithos_url)
        try:
            with caplog.at_level(logging.WARNING):
                await client.write_note(
                    title="Bad item 2",
                    content="# Summary\nContent.",
                    path="papers/arxiv/2026/03",
                    source_url="https://arxiv.org/abs/2601.00005",
                    tags=["profile:ml-research"],
                    confidence=0.8,
                )
            assert "2601.00005" in caplog.text
            assert "missing field" in caplog.text
        finally:
            await client.close()

    async def test_invalid_input_no_abort(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """invalid_input does not raise — run continues."""
        fake_lithos_server.write_responses.append(
            write_error_json("invalid_input", "bad")
        )
        client = LithosClient(url=fake_lithos_url)
        try:
            # Should NOT raise an exception.
            result = await client.write_note(
                title="Skipped item",
                content="# Summary\nContent.",
                path="papers/arxiv/2026/03",
                source_url="https://arxiv.org/abs/2601.00006",
                tags=["profile:ml-research"],
                confidence=0.8,
            )
            assert result.status == "invalid_input"
            # Subsequent writes still work.
            result2 = await client.write_note(
                title="Good item",
                content="# Summary\nContent.",
                path="papers/arxiv/2026/03",
                source_url="https://arxiv.org/abs/2601.00007",
                tags=["profile:ml-research"],
                confidence=0.8,
            )
            assert result2.status == "created"
        finally:
            await client.close()


class TestWriteEnvelopeUnknownStatus:
    """Undocumented statuses (e.g. ``status='error'``) must surface a diagnosable
    detail and a WARNING log so operators can root-cause from logs alone.
    """

    async def test_error_status_captures_detail(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """status='error' surfaces the response ``reason`` as WriteResult.detail."""
        fake_lithos_server.write_responses.append(
            '{"status": "error", "reason": "lithos says no"}'
        )
        client = LithosClient(url=fake_lithos_url)
        try:
            result = await client.write_note(
                title="Broken item",
                content="# Summary\nContent.",
                path="papers/arxiv/2026/03",
                source_url="https://arxiv.org/abs/2601.99999",
                tags=["profile:ml-research"],
                confidence=0.8,
            )
            assert result.status == "error"
            assert result.detail == "lithos says no"
            assert result.source_url == "https://arxiv.org/abs/2601.99999"
        finally:
            await client.close()

    async def test_unknown_status_logs_warning_with_structured_extra(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Undocumented status emits a WARNING carrying status, source_url, detail."""
        import logging

        fake_lithos_server.write_responses.append(
            '{"status": "error", "detail": "constraint failure"}'
        )
        client = LithosClient(url=fake_lithos_url)
        try:
            with caplog.at_level(logging.WARNING, logger="influx.lithos_client"):
                await client.write_note(
                    title="Broken item 2",
                    content="# Summary\nContent.",
                    path="papers/arxiv/2026/03",
                    source_url="https://arxiv.org/abs/2601.99998",
                    tags=["profile:ml-research"],
                    confidence=0.8,
                )
            matching = [
                r
                for r in caplog.records
                if r.levelname == "WARNING"
                and "lithos_write returned non-success" in r.getMessage()
            ]
            assert matching, (
                f"expected warning, got {[r.getMessage() for r in caplog.records]}"
            )
            r = matching[0]
            assert getattr(r, "lithos_status", None) == "error"
            assert getattr(r, "source_url", None) == "https://arxiv.org/abs/2601.99998"
            assert getattr(r, "detail", None) == "constraint failure"
        finally:
            await client.close()


# ── Write envelopes — slug_collision (FR-MCP-7, AC-05-D) ──────────


class TestWriteEnvelopeSlugCollision:
    """``slug_collision`` envelope: retry once with title suffix (AC-05-D)."""

    async def test_arxiv_slug_collision_retry_with_suffix(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """arXiv URL: retry with ` [arXiv <id>]` suffix → succeeds."""
        fake_lithos_server.write_responses.extend(
            [
                '{"status": "slug_collision"}',
                '{"status": "created"}',
            ]
        )
        client = LithosClient(url=fake_lithos_url)
        try:
            result = await client.write_note(
                title="Attention Is All You Need",
                content="# Summary\nTransformer paper.",
                path="papers/arxiv/2026/03",
                source_url="https://arxiv.org/abs/1706.03762",
                tags=["profile:ml-research"],
                confidence=0.9,
            )
            assert result.status == "created"

            write_calls = [
                c for c in fake_lithos_server.calls if c[0] == "lithos_write"
            ]
            assert len(write_calls) == 2
            assert write_calls[0][1]["title"] == ("Attention Is All You Need")
            assert write_calls[1][1]["title"] == (
                "Attention Is All You Need [arXiv 1706.03762]"
            )
        finally:
            await client.close()

    async def test_web_slug_collision_retry_with_host_suffix(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """Web/RSS URL: retry with ` [<host>]` suffix → succeeds."""
        fake_lithos_server.write_responses.extend(
            [
                '{"status": "slug_collision"}',
                '{"status": "created"}',
            ]
        )
        client = LithosClient(url=fake_lithos_url)
        try:
            result = await client.write_note(
                title="Great Blog Post",
                content="# Summary\nBlog content.",
                path="papers/web/2026/03",
                source_url="https://example.com/blog/great-post",
                tags=["profile:ml-research"],
                confidence=0.7,
            )
            assert result.status == "created"

            write_calls = [
                c for c in fake_lithos_server.calls if c[0] == "lithos_write"
            ]
            assert len(write_calls) == 2
            assert write_calls[0][1]["title"] == "Great Blog Post"
            assert write_calls[1][1]["title"] == ("Great Blog Post [example.com]")
        finally:
            await client.close()

    async def test_second_slug_collision_skips(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """Second slug_collision: skip item, no further retry."""
        fake_lithos_server.write_responses.extend(
            [
                '{"status": "slug_collision"}',
                '{"status": "slug_collision"}',
            ]
        )
        client = LithosClient(url=fake_lithos_url)
        try:
            result = await client.write_note(
                title="Duplicate Slug",
                content="# Summary\nContent.",
                path="papers/arxiv/2026/03",
                source_url="https://arxiv.org/abs/2601.99999",
                tags=["profile:ml-research"],
                confidence=0.8,
            )
            assert result.status == "slug_collision"

            write_calls = [
                c for c in fake_lithos_server.calls if c[0] == "lithos_write"
            ]
            assert len(write_calls) == 2  # No third attempt
        finally:
            await client.close()

    async def test_second_slug_collision_logs(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Second slug_collision: warning logged with source_url."""
        import logging

        fake_lithos_server.write_responses.extend(
            [
                '{"status": "slug_collision"}',
                '{"status": "slug_collision"}',
            ]
        )
        client = LithosClient(url=fake_lithos_url)
        try:
            with caplog.at_level(logging.WARNING):
                await client.write_note(
                    title="Dup Slug Log",
                    content="# Summary\nContent.",
                    path="papers/arxiv/2026/03",
                    source_url="https://arxiv.org/abs/2601.88888",
                    tags=["profile:ml-research"],
                    confidence=0.8,
                )
            assert "slug_collision" in caplog.text
            assert "2601.88888" in caplog.text
        finally:
            await client.close()

    async def test_slug_collision_envelope_surfaces_existing_id(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """``slug_collision`` envelope's ``existing_id`` and ``message``
        round-trip into ``WriteResult.detail`` so the operator-facing
        WARNING in scheduler.py names the squatting note rather than
        logging an empty string (2026-05-02 staging incident).

        Both squatters here are distinct real notes (own ``arxiv-id``
        and ``source_url``), so the recovery chain falls through to the
        AC-05-D suffix retry; the suffixed write also collides; the
        final ``detail`` carries the second squatter's id.
        """
        fake_lithos_server.write_responses.extend(
            [
                # First attempt collides — lithos returns the diagnostic envelope.
                (
                    '{"status": "slug_collision",'
                    ' "existing_id": "doc-squatter-123",'
                    ' "message": "Slug \'omnirobothome-...\' already in use'
                    " by document 'doc-squatter-123'\","
                    ' "warnings": []}'
                ),
                # Suffix retry collides as well — same diagnostic shape.
                (
                    '{"status": "slug_collision",'
                    ' "existing_id": "doc-squatter-456",'
                    ' "message": "Slug \'omnirobothome-...-arxiv-2601-77777\''
                    " already in use by document 'doc-squatter-456'\","
                    ' "warnings": []}'
                ),
            ]
        )
        # Both squatters look like genuinely-distinct papers so the
        # recovery dispatch falls through to the suffix retry rather
        # than reclaiming or treating as duplicate.
        fake_lithos_server.read_responses.extend(
            [
                '{"id": "doc-squatter-123", "title": "Other A",'
                ' "content": "real body", "tags": ["arxiv-id:9999.11111"]}',
                '{"id": "doc-squatter-456", "title": "Other B",'
                ' "content": "real body", "tags": ["arxiv-id:9999.22222"]}',
            ]
        )
        client = LithosClient(url=fake_lithos_url)
        try:
            result = await client.write_note(
                title="Diagnostic Slug",
                content="# Summary\nContent.",
                path="papers/arxiv/2026/03",
                source_url="https://arxiv.org/abs/2601.77777",
                tags=["profile:ml-research"],
                confidence=0.8,
            )
        finally:
            await client.close()

        assert result.status == "slug_collision"
        # Issue #32: the exhausted-path detail must enumerate BOTH the
        # first squatter (whose id is otherwise lost on retry) AND the
        # retry squatter, with their respective titles, so an operator
        # can clean both with one command.
        assert result.detail
        assert "first_existing_id=doc-squatter-123" in result.detail
        assert "retry_existing_id=doc-squatter-456" in result.detail
        assert "first_slug='Diagnostic Slug'" in result.detail
        assert "retry_slug='Diagnostic Slug [arXiv 2601.77777]'" in result.detail


class TestWriteSlugCollisionRecovery:
    """#31: squatter-shape dispatch (duplicate / reclaim / distinct)."""

    async def test_recovers_as_duplicate_when_squatter_has_matching_arxiv_id(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """If the squatter carries ``arxiv-id:<id>`` matching the incoming
        write, treat as ``duplicate`` (Lithos's URL-dedup missed it).
        """
        fake_lithos_server.write_responses.append(
            '{"status": "slug_collision",'
            ' "existing_id": "doc-dup-1",'
            ' "message": "Slug already in use",'
            ' "warnings": []}'
        )
        # Squatter carries the same arxiv-id, no source_url.
        fake_lithos_server.read_responses.append(
            '{"id": "doc-dup-1", "title": "Different Title",'
            ' "content": "real content here",'
            ' "tags": ["arxiv-id:2604.28197", "source:arxiv"]}'
        )
        client = LithosClient(url=fake_lithos_url)
        try:
            result = await client.write_note(
                title="OmniRobotHome",
                content="# Summary\nContent.",
                path="papers/arxiv/2026/04",
                source_url="https://arxiv.org/abs/2604.28197",
                tags=["profile:staging-robotics"],
                confidence=0.8,
            )
        finally:
            await client.close()

        assert result.status == "duplicate"
        assert "arxiv-id:2604.28197" in result.detail
        # Only ONE lithos_write — no suffix retry was needed because
        # the duplicate path returns immediately.
        write_calls = [c for c in fake_lithos_server.calls if c[0] == "lithos_write"]
        assert len(write_calls) == 1

    async def test_reclaims_empty_squatter_then_retries_original_slug(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """If the squatter is an empty residue (no tags, no source_url,
        empty body) — like the OmniRobotHome ``006bbcb8-…`` case — delete
        it and re-issue the original write with the same slug.
        """
        fake_lithos_server.write_responses.extend(
            [
                # Initial collision.
                '{"status": "slug_collision", "existing_id": "doc-stale-1",'
                ' "message": "Slug already in use", "warnings": []}',
                # Re-issue after reclaim succeeds.
                write_ok_json("note-reclaimed"),
            ]
        )
        fake_lithos_server.read_responses.append(
            '{"id": "doc-stale-1", "title": "OmniRobotHome", "content": "", "tags": []}'
        )
        client = LithosClient(url=fake_lithos_url)
        try:
            result = await client.write_note(
                title="OmniRobotHome",
                content="# Summary\nContent.",
                path="papers/arxiv/2026/04",
                source_url="https://arxiv.org/abs/2604.28197",
                tags=["profile:staging-robotics"],
                confidence=0.8,
            )
        finally:
            await client.close()

        assert result.status == "created"
        assert result.note_id == "note-reclaimed"
        # Two writes (initial + reclaim retry) plus one delete in between.
        tools_called = [c[0] for c in fake_lithos_server.calls]
        assert tools_called.count("lithos_write") == 2
        assert tools_called.count("lithos_delete") == 1
        # The delete must target the squatter id.
        delete_call = next(
            c for c in fake_lithos_server.calls if c[0] == "lithos_delete"
        )
        assert delete_call[1]["id"] == "doc-stale-1"

    async def test_distinct_squatter_falls_back_to_suffix_retry(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """If the squatter is a real, different doc — same slugified title
        but different paper — fall back to the AC-05-D suffix retry.
        """
        fake_lithos_server.write_responses.extend(
            [
                # Initial collision.
                '{"status": "slug_collision", "existing_id": "doc-other-1",'
                ' "message": "Slug already in use", "warnings": []}',
                # Suffixed retry succeeds.
                write_ok_json("note-suffixed"),
            ]
        )
        # Squatter has its own metadata — different paper, same slug.
        fake_lithos_server.read_responses.append(
            '{"id": "doc-other-1", "title": "Some Other Paper",'
            ' "content": "real body text", "tags": ["arxiv-id:9999.99999"],'
            ' "source_url": "https://arxiv.org/abs/9999.99999"}'
        )
        client = LithosClient(url=fake_lithos_url)
        try:
            result = await client.write_note(
                title="OmniRobotHome",
                content="# Summary\nContent.",
                path="papers/arxiv/2026/04",
                source_url="https://arxiv.org/abs/2604.28197",
                tags=["profile:staging-robotics"],
                confidence=0.8,
            )
        finally:
            await client.close()

        assert result.status == "created"
        assert result.note_id == "note-suffixed"
        write_calls = [c for c in fake_lithos_server.calls if c[0] == "lithos_write"]
        # Initial + suffix retry; no delete.
        assert len(write_calls) == 2
        assert all(c[0] != "lithos_delete" for c in fake_lithos_server.calls)
        # Suffixed write must carry the ``[arXiv …]`` suffix.
        assert "[arXiv 2604.28197]" in write_calls[1][1]["title"]

    async def test_stacked_residues_recovered_in_round_two(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """Squatter A is distinct → suffix retry; suffixed slug is itself a
        reclaimable residue → delete B, re-issue suffixed write.

        This is the worst real-world case for the OmniRobotHome shape:
        residues at both the natural and suffixed slugs.
        """
        fake_lithos_server.write_responses.extend(
            [
                # Initial collision (squatter A — distinct).
                '{"status": "slug_collision", "existing_id": "doc-a",'
                ' "message": "Slug already in use", "warnings": []}',
                # Suffix retry collides (squatter B — reclaimable).
                '{"status": "slug_collision", "existing_id": "doc-b-residue",'
                ' "message": "Slug already in use", "warnings": []}',
                # After reclaiming B, the suffixed write succeeds.
                write_ok_json("note-after-reclaim"),
            ]
        )
        fake_lithos_server.read_responses.extend(
            [
                # Squatter A — real distinct paper.
                '{"id": "doc-a", "title": "Other Paper", "content": "real",'
                ' "tags": ["arxiv-id:9999.99999"]}',
                # Squatter B — empty residue.
                '{"id": "doc-b-residue", "title": "OmniRobotHome",'
                ' "content": "", "tags": []}',
            ]
        )
        client = LithosClient(url=fake_lithos_url)
        try:
            result = await client.write_note(
                title="OmniRobotHome",
                content="# Summary\nContent.",
                path="papers/arxiv/2026/04",
                source_url="https://arxiv.org/abs/2604.28197",
                tags=["profile:staging-robotics"],
                confidence=0.8,
            )
        finally:
            await client.close()

        assert result.status == "created"
        assert result.note_id == "note-after-reclaim"
        tools_called = [c[0] for c in fake_lithos_server.calls]
        # Initial + suffix + reclaim-retry = 3 writes; 1 delete (of B only).
        assert tools_called.count("lithos_write") == 3
        assert tools_called.count("lithos_delete") == 1
        delete_call = next(
            c for c in fake_lithos_server.calls if c[0] == "lithos_delete"
        )
        assert delete_call[1]["id"] == "doc-b-residue"

    async def test_unrecoverable_collision_returns_slug_collision(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """Both attempts collide with distinct real notes — chain exhausted.

        The result must remain ``slug_collision`` so the scheduler routes
        the write to the unresolved-collisions backlog.
        """
        fake_lithos_server.write_responses.extend(
            [
                '{"status": "slug_collision", "existing_id": "doc-a",'
                ' "message": "Slug A in use", "warnings": []}',
                '{"status": "slug_collision", "existing_id": "doc-b",'
                ' "message": "Slug B in use", "warnings": []}',
            ]
        )
        fake_lithos_server.read_responses.extend(
            [
                '{"id": "doc-a", "title": "Real A", "content": "real",'
                ' "tags": ["arxiv-id:9999.11111"]}',
                '{"id": "doc-b", "title": "Real B", "content": "real",'
                ' "tags": ["arxiv-id:9999.22222"]}',
            ]
        )
        client = LithosClient(url=fake_lithos_url)
        try:
            result = await client.write_note(
                title="OmniRobotHome",
                content="# Summary\nContent.",
                path="papers/arxiv/2026/04",
                source_url="https://arxiv.org/abs/2604.28197",
                tags=["profile:staging-robotics"],
                confidence=0.8,
            )
        finally:
            await client.close()

        assert result.status == "slug_collision"
        # No deletes attempted (both squatters were 'distinct').
        assert all(c[0] != "lithos_delete" for c in fake_lithos_server.calls)
        # Issue #32: when the recovery chain is exhausted, BOTH squatter
        # ids must surface in the final detail so an operator can clean
        # both with one command.
        assert "first_existing_id=doc-a" in result.detail
        assert "retry_existing_id=doc-b" in result.detail
        assert "first_slug='OmniRobotHome'" in result.detail
        assert "retry_slug='OmniRobotHome [arXiv 2604.28197]'" in result.detail


class TestSlugCollisionUrlIdentityRecovery:
    """Issue #148: source-URL identity pre-check short-circuits slug_collision.

    When ``lithos_cache_lookup`` (keyed on the incoming ``source_url``)
    reports a hit before suffix-retry, the recovery path treats the
    write as a duplicate without descending into squatter inspection
    or suffix retry.  Converts repeated-run noise into a clean dedupe.
    """

    async def test_url_hit_short_circuits_to_duplicate(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """A source-URL cache hit during slug_collision recovery means
        Lithos already owns the URL; surface as duplicate, no suffix
        retry, no squatter read.
        """
        fake_lithos_server.write_responses.append(
            '{"status": "slug_collision", "existing_id": "doc-other",'
            ' "message": "Slug already in use", "warnings": []}'
        )
        fake_lithos_server.cache_lookup_responses.append(
            cache_hit_json(
                "https://arxiv.org/abs/2604.28197", note_id="note-existing-99"
            )
        )
        client = LithosClient(url=fake_lithos_url)
        try:
            result = await client.write_note(
                title="Some Paper",
                content="# Summary\nContent.",
                path="papers/arxiv/2026/04",
                source_url="https://arxiv.org/abs/2604.28197",
                tags=["profile:staging-robotics"],
                confidence=0.8,
            )
        finally:
            await client.close()

        assert result.status == "duplicate"
        assert "source_url already in lithos" in result.detail
        assert "note-existing-99" in result.detail
        assert result.note_id == "note-existing-99"
        # Only the initial write should have run — no suffix retry.
        write_calls = [c for c in fake_lithos_server.calls if c[0] == "lithos_write"]
        assert len(write_calls) == 1
        # The squatter must NOT have been read; the pre-check obviates it.
        # The only read is of the note that owns the URL, for the
        # multi-profile merge (c1196e30) — here an empty, non-Influx doc,
        # so nothing is written.
        read_calls = [c for c in fake_lithos_server.calls if c[0] == "lithos_read"]
        assert [c[1]["id"] for c in read_calls] == ["note-existing-99"]
        # And the cache_lookup was keyed on the source URL only (issue #128 shape).
        cache_calls = [
            c for c in fake_lithos_server.calls if c[0] == "lithos_cache_lookup"
        ]
        assert len(cache_calls) == 1
        assert cache_calls[0][1]["source_url"] == "https://arxiv.org/abs/2604.28197"
        assert cache_calls[0][1]["query"] == "https://arxiv.org/abs/2604.28197"

    async def test_url_miss_falls_through_to_squatter_inspection(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """When the URL pre-check misses, the chain continues into the
        existing squatter-shape dispatch (#31).
        """
        fake_lithos_server.write_responses.extend(
            [
                # First attempt collides.
                '{"status": "slug_collision", "existing_id": "doc-dup-1",'
                ' "message": "Slug already in use", "warnings": []}',
            ]
        )
        # cache_lookup returns no hit — the pre-check is a noop.
        fake_lithos_server.cache_lookup_responses.append(
            '{"hit": false, "stale_exists": false}'
        )
        # Squatter carries the same arxiv-id, so classification still
        # returns duplicate via the #31 path.
        fake_lithos_server.read_responses.append(
            '{"id": "doc-dup-1", "title": "Different Title",'
            ' "content": "real content",'
            ' "tags": ["arxiv-id:2604.28197", "source:arxiv"]}'
        )
        client = LithosClient(url=fake_lithos_url)
        try:
            result = await client.write_note(
                title="OmniRobotHome",
                content="# Summary\nContent.",
                path="papers/arxiv/2026/04",
                source_url="https://arxiv.org/abs/2604.28197",
                tags=["profile:staging-robotics"],
                confidence=0.8,
            )
        finally:
            await client.close()

        # Still recovered as duplicate, just via the squatter-shape path.
        assert result.status == "duplicate"
        assert "arxiv-id:2604.28197" in result.detail
        # And the squatter WAS read this time — once for inspection and once
        # by the multi-profile merge, which leaves it alone because it is
        # not Influx-authored (one write: the original create).
        read_calls = [c for c in fake_lithos_server.calls if c[0] == "lithos_read"]
        assert [c[1]["id"] for c in read_calls] == ["doc-dup-1", "doc-dup-1"]
        write_calls = [c for c in fake_lithos_server.calls if c[0] == "lithos_write"]
        assert len(write_calls) == 1

    async def test_url_neighbour_falls_through_to_squatter_inspection(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """Lithos e4300784: a semantic-neighbour "hit" on the URL pre-check
        must not turn a distinct-paper collision into ``duplicate``.
        """
        fake_lithos_server.write_responses.extend(
            [
                '{"status": "slug_collision", "existing_id": "doc-other",'
                ' "message": "Slug already in use", "warnings": []}',
                '{"status": "created", "id": "note-new"}',
            ]
        )
        fake_lithos_server.cache_lookup_responses.append(
            cache_hit_json(
                "https://arxiv.org/abs/2501.11111", note_id="doc-other", match=None
            )
        )
        fake_lithos_server.read_responses.append(
            '{"id": "doc-other", "title": "Some Paper",'
            ' "content": "real content",'
            ' "source_url": "https://arxiv.org/abs/2501.11111",'
            ' "tags": ["arxiv-id:2501.11111", "source:arxiv"]}'
        )
        client = LithosClient(url=fake_lithos_url)
        try:
            result = await client.write_note(
                title="Some Paper",
                content="# Summary\nContent.",
                path="papers/arxiv/2026/04",
                source_url="https://arxiv.org/abs/2604.28197",
                tags=["profile:staging-robotics"],
                confidence=0.8,
            )
        finally:
            await client.close()

        # Distinct squatter → suffix retry → created, not a false duplicate.
        assert result.status == "created"
        write_calls = [c for c in fake_lithos_server.calls if c[0] == "lithos_write"]
        assert len(write_calls) == 2
        assert write_calls[1][1]["title"] == "Some Paper [arXiv 2604.28197]"

    async def test_url_precheck_failure_falls_through(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A malformed ``cache_lookup`` response must not crash recovery;
        the chain still runs and the squatter is inspected normally.
        """
        import logging

        fake_lithos_server.write_responses.append(
            '{"status": "slug_collision", "existing_id": "doc-dup-1",'
            ' "message": "Slug already in use", "warnings": []}'
        )
        # Malformed JSON → LithosError("malformed_tool_response")
        fake_lithos_server.cache_lookup_responses.append("{not-json")
        # Squatter is the same paper by arxiv-id.
        fake_lithos_server.read_responses.append(
            '{"id": "doc-dup-1", "title": "x",'
            ' "content": "real", "tags": ["arxiv-id:2604.28197"]}'
        )
        client = LithosClient(url=fake_lithos_url)
        try:
            with caplog.at_level(logging.WARNING):
                result = await client.write_note(
                    title="Paper",
                    content="# Summary\nContent.",
                    path="papers/arxiv/2026/04",
                    source_url="https://arxiv.org/abs/2604.28197",
                    tags=["profile:staging-robotics"],
                    confidence=0.8,
                )
        finally:
            await client.close()

        # Pre-check failure is logged but the squatter-shape recovery
        # still classifies the write as duplicate.
        assert result.status == "duplicate"
        assert any(
            "url-identity pre-check failed" in r.getMessage() for r in caplog.records
        )

    async def test_idempotent_repeated_runs_no_unresolved_noise(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A second scheduled run that re-encounters an existing note
        must NOT log ``slug_collision unresolved after recovery``.

        Regression coverage for the AC: "Ingestion path remains
        idempotent for repeated scheduled runs."
        """
        import logging

        # Both runs hit slug_collision (squatter exists under a
        # different slug), but URL identity recovers both.
        fake_lithos_server.write_responses.extend(
            [
                '{"status": "slug_collision", "existing_id": "doc-x",'
                ' "message": "Slug in use", "warnings": []}',
                '{"status": "slug_collision", "existing_id": "doc-x",'
                ' "message": "Slug in use", "warnings": []}',
            ]
        )
        fake_lithos_server.cache_lookup_responses.extend(
            [
                cache_hit_json(
                    "https://arxiv.org/abs/2604.99999", note_id="note-already"
                ),
                cache_hit_json(
                    "https://arxiv.org/abs/2604.99999", note_id="note-already"
                ),
            ]
        )
        client = LithosClient(url=fake_lithos_url)
        try:
            with caplog.at_level(logging.WARNING):
                for _ in range(2):
                    result = await client.write_note(
                        title="Idempotent Paper",
                        content="# Summary\n",
                        path="papers/arxiv/2026/04",
                        source_url="https://arxiv.org/abs/2604.99999",
                        tags=["profile:staging-robotics"],
                        confidence=0.8,
                    )
                    assert result.status == "duplicate"
        finally:
            await client.close()

        # No unresolved-collision warning emitted on either pass.
        assert not any(
            "slug_collision unresolved after recovery" in r.getMessage()
            for r in caplog.records
        )


# ── Write envelopes — duplicate → multi-profile merge (FR-NOTE-6) ──


_MERGE_URL = "https://arxiv.org/abs/2601.11111"
_MERGE_TITLE = "Shared Paper"
_MERGE_BASE_TAGS = ["source:arxiv", "ingested-by:influx", "schema:1"]


def _merge_note(
    profile: str,
    score: int,
    *,
    full_text: str | None = None,
    user_notes: str | None = None,
) -> str:
    from influx.renderer import ProfileRelevanceEntry, render_note

    return render_note(
        title=_MERGE_TITLE,
        tags=[f"profile:{profile}", "ingested-by:influx"],
        confidence=score / 10,
        archive_path="arxiv/2026/01/2601.11111.pdf",
        summary=f"Summary written for {profile}.",
        keywords=[],
        profile_entries=[
            ProfileRelevanceEntry(
                profile_name=profile, score=score, reason=f"Relevant to {profile}."
            )
        ],
        full_text=full_text,
        user_notes=user_notes,
    )


def _writes(server: FakeLithosServer) -> list[dict[str, Any]]:
    return [args for name, args in server.calls if name == "lithos_write"]


def _reads(server: FakeLithosServer) -> list[dict[str, Any]]:
    return [args for name, args in server.calls if name == "lithos_read"]


async def _write_incoming(
    url: str,
    *,
    profile: str = "knowledge-systems",
    score: int = 7,
    full_text: str | None = None,
    extra_tags: tuple[str, ...] = (),
) -> WriteResult:
    client = LithosClient(url=url)
    try:
        return await client.write_note(
            title=_MERGE_TITLE,
            content=_merge_note(profile, score, full_text=full_text),
            path="papers/arxiv/2026/01",
            source_url=_MERGE_URL,
            tags=[*_MERGE_BASE_TAGS, f"profile:{profile}", *extra_tags],
            confidence=score / 10,
        )
    finally:
        await client.close()


class TestWriteEnvelopeDuplicateMerge:
    """``duplicate`` naming the existing note → read, merge, update (c1196e30).

    Lithos answers a create-path write for a ``source_url`` it already
    holds with ``duplicate`` + ``duplicate_of.id``; a ``version_conflict``
    only comes back from an update whose ``expected_version`` is stale.
    """

    async def test_second_profile_merges_into_existing_note(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        fake_lithos_server.write_responses.extend(
            [
                duplicate_json("note-042", title=_MERGE_TITLE, source_url=_MERGE_URL),
                write_ok_json("note-042", status="updated"),
            ]
        )
        fake_lithos_server.read_responses.append(
            read_note_json(
                "note-042",
                title=_MERGE_TITLE,
                content=_merge_note("ai-agents", 8),
                tags=[
                    *_MERGE_BASE_TAGS,
                    "profile:ai-agents",
                    "reading-list",
                    "influx:rejected:robotics",
                ],
                version=3,
                confidence=0.8,
            )
        )

        result = await _write_incoming(fake_lithos_url)

        assert result.status == "updated"
        assert result.note_id == "note-042"
        assert [r["id"] for r in _reads(fake_lithos_server)] == ["note-042"]
        create, update = _writes(fake_lithos_server)
        assert create["id"] is None
        assert update["id"] == "note-042"
        assert update["expected_version"] == 3
        assert update["title"] == _MERGE_TITLE
        # Path, source_url and note_type are left for Lithos to preserve.
        assert update["path"] == ""
        assert update["source_url"] == ""
        assert update["note_type"] == ""
        assert {
            "profile:ai-agents",
            "profile:knowledge-systems",
            "reading-list",
            "influx:rejected:robotics",
        } <= set(update["tags"])
        assert "### ai-agents\nScore: 8/10" in update["content"]
        assert "### knowledge-systems\nScore: 7/10" in update["content"]
        assert update["confidence"] == 0.8

    async def test_profile_already_on_note_writes_nothing(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        fake_lithos_server.write_responses.append(duplicate_json("note-043"))
        fake_lithos_server.read_responses.append(
            read_note_json(
                "note-043",
                title=_MERGE_TITLE,
                content=_merge_note("knowledge-systems", 8),
                tags=[*_MERGE_BASE_TAGS, "profile:knowledge-systems"],
            )
        )

        result = await _write_incoming(fake_lithos_url)

        assert result.status == "duplicate"
        assert result.note_id == "note-043"
        assert len(_writes(fake_lithos_server)) == 1

    async def test_note_not_written_by_influx_is_left_alone(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        fake_lithos_server.write_responses.append(duplicate_json("note-044"))
        fake_lithos_server.read_responses.append(
            read_note_json(
                "note-044",
                title="Someone's research note",
                content="# Someone's research note\n\nNotes on the paper.",
                tags=["research", "profile:ai-agents"],
            )
        )

        result = await _write_incoming(fake_lithos_url)

        assert result.status == "duplicate"
        assert result.note_id == "note-044"
        assert len(_writes(fake_lithos_server)) == 1

    async def test_duplicate_without_duplicate_of_is_plain_duplicate(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        fake_lithos_server.write_responses.append(
            json.dumps({"status": "duplicate", "duplicate_of": None, "warnings": []})
        )

        result = await _write_incoming(fake_lithos_url)

        assert result.status == "duplicate"
        assert result.note_id == ""
        assert _reads(fake_lithos_server) == []

    async def test_unreadable_existing_note_falls_back_to_duplicate(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        fake_lithos_server.write_responses.append(duplicate_json("note-045"))
        fake_lithos_server.read_responses.append("not json")

        result = await _write_incoming(fake_lithos_url)

        assert result.status == "duplicate"
        assert result.note_id == "note-045"
        assert len(_writes(fake_lithos_server)) == 1

    async def test_stale_version_rereads_and_retries_once(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        fake_lithos_server.write_responses.extend(
            [
                duplicate_json("note-046"),
                json.dumps(
                    {
                        "status": "version_conflict",
                        "message": "Version conflict: expected 3, got 4",
                        "current_version": 4,
                        "warnings": [],
                    }
                ),
                write_ok_json("note-046", status="updated"),
            ]
        )
        for version, profile in ((3, "ai-agents"), (4, "robotics")):
            fake_lithos_server.read_responses.append(
                read_note_json(
                    "note-046",
                    title=_MERGE_TITLE,
                    content=_merge_note(profile, 8),
                    tags=[*_MERGE_BASE_TAGS, f"profile:{profile}"],
                    version=version,
                )
            )

        result = await _write_incoming(fake_lithos_url)

        assert result.status == "updated"
        assert len(_reads(fake_lithos_server)) == 2
        _create, first, retry = _writes(fake_lithos_server)
        assert first["expected_version"] == 3
        assert retry["expected_version"] == 4
        # The retry merges into what the concurrent writer left behind.
        assert "profile:robotics" in retry["tags"]
        assert "### robotics" in retry["content"]

    async def test_second_version_conflict_gives_up_and_logs(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        import logging

        conflict = json.dumps(
            {"status": "version_conflict", "message": "stale", "current_version": 9}
        )
        fake_lithos_server.write_responses.extend(
            [duplicate_json("note-047"), conflict, conflict]
        )
        for _ in range(2):
            fake_lithos_server.read_responses.append(
                read_note_json(
                    "note-047",
                    title=_MERGE_TITLE,
                    content=_merge_note("ai-agents", 8),
                    tags=[*_MERGE_BASE_TAGS, "profile:ai-agents"],
                )
            )

        with caplog.at_level(logging.WARNING):
            result = await _write_incoming(fake_lithos_url)

        assert result.status == "version_conflict"
        assert result.note_id == "note-047"
        assert len(_writes(fake_lithos_server)) == 3  # no third update
        assert "version_conflict" in caplog.text
        assert "2601.11111" in caplog.text

    async def test_richer_incoming_body_keeps_user_notes_and_repair(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        repair = "## Repair\n- tier2_attempts: 3\n- tier3_attempts: 0\n"
        existing = _merge_note("ai-agents", 7).replace(
            "## Profile Relevance", f"{repair}\n## Profile Relevance"
        )
        # Byte-exact User Notes region, trailing whitespace included.
        existing_region = "## User Notes\nKeep verbatim.  \n\n\n"
        existing = existing[: existing.index("## User Notes")] + existing_region
        fake_lithos_server.write_responses.extend(
            [duplicate_json("note-048"), write_ok_json("note-048", status="updated")]
        )
        fake_lithos_server.read_responses.append(
            read_note_json(
                "note-048",
                title=_MERGE_TITLE,
                content=existing,
                tags=[*_MERGE_BASE_TAGS, "profile:ai-agents", "influx:tier2-terminal"],
            )
        )

        await _write_incoming(
            fake_lithos_url,
            score=9,
            # A mid-line "## User Notes" literal must not truncate the body.
            full_text="See the ## User Notes section below.",
            extra_tags=("full-text", "text:pdf"),
        )

        update = _writes(fake_lithos_server)[1]
        assert "## Full Text\nSee the ## User Notes section below." in update["content"]
        assert update["content"].endswith(existing_region)
        assert "tier2_attempts: 3" in update["content"]
        assert "full-text" in update["tags"]
        assert "influx:tier2-terminal" not in update["tags"]

    async def test_poorer_incoming_body_keeps_existing_full_text(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        fake_lithos_server.write_responses.extend(
            [duplicate_json("note-049"), write_ok_json("note-049", status="updated")]
        )
        fake_lithos_server.read_responses.append(
            read_note_json(
                "note-049",
                title=_MERGE_TITLE,
                content=_merge_note("ai-agents", 9, full_text="The whole paper."),
                tags=[*_MERGE_BASE_TAGS, "profile:ai-agents", "full-text", "text:html"],
            )
        )

        await _write_incoming(fake_lithos_url, extra_tags=("text:abstract-only",))

        update = _writes(fake_lithos_server)[1]
        assert "## Full Text\nThe whole paper." in update["content"]
        assert "Summary written for knowledge-systems." not in update["content"]
        assert {"full-text", "text:html", "profile:knowledge-systems"} <= set(
            update["tags"]
        )
        assert "text:abstract-only" not in update["tags"]

    async def test_too_large_richer_body_falls_back_to_existing_body(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        fake_lithos_server.write_responses.extend(
            [
                duplicate_json("note-050"),
                write_error_json("content_too_large", "too big"),
                write_ok_json("note-050", status="updated"),
            ]
        )
        fake_lithos_server.read_responses.append(
            read_note_json(
                "note-050",
                title=_MERGE_TITLE,
                content=_merge_note("ai-agents", 7),
                tags=[*_MERGE_BASE_TAGS, "profile:ai-agents"],
                version=2,
            )
        )

        result = await _write_incoming(
            fake_lithos_url, score=9, full_text="Huge.", extra_tags=("full-text",)
        )

        assert result.status == "updated"
        _create, too_large, fallback = _writes(fake_lithos_server)
        assert "Huge." in too_large["content"]
        assert "Huge." not in fallback["content"]
        assert fallback["expected_version"] == 2
        assert "profile:knowledge-systems" in fallback["tags"]
        assert "full-text" not in fallback["tags"]

    async def test_missing_version_skips_the_merge(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Without a version the update would be an unguarded overwrite."""
        import logging

        fake_lithos_server.write_responses.append(duplicate_json("note-052"))
        fake_lithos_server.read_responses.append(
            json.dumps(
                {
                    "id": "note-052",
                    "title": _MERGE_TITLE,
                    "content": _merge_note("ai-agents", 8),
                    "metadata": {"tags": [*_MERGE_BASE_TAGS, "profile:ai-agents"]},
                }
            )
        )

        with caplog.at_level(logging.WARNING):
            result = await _write_incoming(fake_lithos_url)

        assert result.status == "duplicate"
        assert len(_writes(fake_lithos_server)) == 1
        assert "no version" in caplog.text

    async def test_fallback_body_also_too_large_is_skipped(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        import logging

        too_large = write_error_json("content_too_large", "too big")
        fake_lithos_server.write_responses.extend(
            [duplicate_json("note-053"), too_large, too_large]
        )
        fake_lithos_server.read_responses.append(
            read_note_json(
                "note-053",
                title=_MERGE_TITLE,
                content=_merge_note("ai-agents", 7),
                tags=[*_MERGE_BASE_TAGS, "profile:ai-agents"],
            )
        )

        with caplog.at_level(logging.WARNING):
            result = await _write_incoming(
                fake_lithos_url, score=9, full_text="Huge.", extra_tags=("full-text",)
            )

        assert result.status == "content_too_large_skipped"
        assert result.note_id == "note-053"
        assert len(_writes(fake_lithos_server)) == 3
        assert "content_too_large" in caplog.text

    async def test_slug_collision_recovered_as_duplicate_merges(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """The slug-collision URL pre-check names the note; merge into it."""
        fake_lithos_server.write_responses.extend(
            [
                json.dumps(
                    {
                        "status": "slug_collision",
                        "existing_id": "note-054",
                        "message": "slug taken",
                        "warnings": [],
                    }
                ),
                write_ok_json("note-054", status="updated"),
            ]
        )
        fake_lithos_server.cache_lookup_responses.append(
            cache_hit_json(_MERGE_URL, note_id="note-054")
        )
        fake_lithos_server.read_responses.append(
            read_note_json(
                "note-054",
                title=_MERGE_TITLE,
                content=_merge_note("ai-agents", 8),
                tags=[*_MERGE_BASE_TAGS, "profile:ai-agents"],
                version=6,
            )
        )

        result = await _write_incoming(fake_lithos_url)

        assert result.status == "updated"
        update = _writes(fake_lithos_server)[1]
        assert update["id"] == "note-054"
        assert update["expected_version"] == 6
        assert "profile:knowledge-systems" in update["tags"]

    async def test_slug_collision_squatter_duplicate_merges(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """The URL pre-check misses (the stored note has an older http URL)
        but squatter inspection matches it by arxiv-id: merge into it by
        the id inspection already read (PR #304 review)."""
        squatter = read_note_json(
            "note-055",
            title=_MERGE_TITLE,
            content=_merge_note("ai-agents", 8),
            tags=[*_MERGE_BASE_TAGS, "arxiv-id:2601.11111", "profile:ai-agents"],
            version=3,
            source_url="http://arxiv.org/abs/2601.11111",
        )
        fake_lithos_server.write_responses.extend(
            [
                json.dumps(
                    {
                        "status": "slug_collision",
                        "existing_id": "note-055",
                        "message": "slug taken",
                        "warnings": [],
                    }
                ),
                write_ok_json("note-055", status="updated"),
            ]
        )
        # One read for squatter inspection, one for the merge.
        fake_lithos_server.read_responses.extend([squatter, squatter])

        result = await _write_incoming(fake_lithos_url)

        assert result.status == "updated"
        assert result.note_id == "note-055"
        update = _writes(fake_lithos_server)[1]
        assert update["id"] == "note-055"
        assert update["expected_version"] == 3
        assert "profile:knowledge-systems" in update["tags"]
        # The merge leaves the stored (older) source_url alone.
        assert update["source_url"] == ""

    async def test_trimmed_create_retry_that_hits_duplicate_still_merges(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """Lithos checks size before the source_url index, so an oversized
        create for a known URL is ``content_too_large`` first and only the
        trimmed retry comes back ``duplicate``."""
        fake_lithos_server.write_responses.extend(
            [
                write_error_json("content_too_large", "too big"),
                duplicate_json("note-051"),
                write_ok_json("note-051", status="updated"),
            ]
        )
        fake_lithos_server.read_responses.append(
            read_note_json(
                "note-051",
                title=_MERGE_TITLE,
                content=_merge_note("ai-agents", 8),
                tags=[*_MERGE_BASE_TAGS, "profile:ai-agents"],
            )
        )

        result = await _write_incoming(
            fake_lithos_url, full_text="Huge.", extra_tags=("full-text",)
        )

        assert result.status == "updated"
        assert result.note_id == "note-051"
        update = _writes(fake_lithos_server)[2]
        assert update["id"] == "note-051"
        assert "Huge." not in update["content"]
        assert "profile:knowledge-systems" in update["tags"]


# ── Write envelopes — content_too_large (§9.7, AC-05-F) ───────────


_CONTENT_WITH_TIERS = (
    "# Summary\nTransformer paper.\n\n"
    "## Full Text\n\n"
    "### Introduction\nIntro text.\n\n"
    "### Methods\nMethods text.\n\n"
    "## Claims\n- Claim 1\n\n"
    "## User Notes\nKeep this."
)


class TestWriteEnvelopeContentTooLarge:
    """``content_too_large``: trim Tier 2 retry + create-path skip."""

    async def test_first_retry_drops_tier2_and_succeeds(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """First content_too_large → drop Tier 2, retry → succeeds."""
        fake_lithos_server.write_responses.extend(
            [
                write_error_json("content_too_large"),
                '{"status": "created"}',
            ]
        )
        client = LithosClient(url=fake_lithos_url)
        try:
            result = await client.write_note(
                title="Big Paper",
                content=_CONTENT_WITH_TIERS,
                path="papers/arxiv/2026/03",
                source_url="https://arxiv.org/abs/2601.50001",
                tags=["profile:ml-research"],
                confidence=0.9,
            )
            assert result.status == "created"

            write_calls = [
                c for c in fake_lithos_server.calls if c[0] == "lithos_write"
            ]
            assert len(write_calls) == 2

            # First call has full content.
            assert "## Full Text" in write_calls[0][1]["content"]
            # Retry has Tier 2 removed but Tier 1 + Tier 3 kept.
            retry_content = write_calls[1][1]["content"]
            assert "## Full Text" not in retry_content
            assert "Transformer paper" in retry_content
            assert "## Claims" in retry_content
            assert "## User Notes" in retry_content
        finally:
            await client.close()

    async def test_first_retry_preserves_user_notes_bytes(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """Tier-2 trim preserves the ``## User Notes`` region byte-exactly.

        PR 3 routed the oversize trim through ``canonical_note.drop_tier2``,
        which drops the legacy whole-document ``rstrip()``. Trailing spaces
        and blank lines in User Notes now survive the retry (the byte-exact
        User Notes invariant now holds on the trim path, not just on write).
        """
        content = (
            "# Summary\nTransformer paper.\n\n"
            "## Full Text\n\nbody text\n\n"
            "## Claims\n- Claim 1\n\n"
            "## User Notes\nKeep this.  \n\n"
        )
        fake_lithos_server.write_responses.extend(
            [
                write_error_json("content_too_large"),
                '{"status": "created"}',
            ]
        )
        client = LithosClient(url=fake_lithos_url)
        try:
            await client.write_note(
                title="Big Paper",
                content=content,
                path="papers/arxiv/2026/03",
                source_url="https://arxiv.org/abs/2601.50002",
                tags=["profile:ml-research"],
                confidence=0.9,
            )
            write_calls = [
                c for c in fake_lithos_server.calls if c[0] == "lithos_write"
            ]
            retry_content = write_calls[1][1]["content"]
            assert "## Full Text" not in retry_content
            # Trailing spaces + blank lines preserved verbatim (legacy rstrip
            # would have truncated to "Keep this.").
            assert retry_content.endswith("## User Notes\nKeep this.  \n\n")
        finally:
            await client.close()

    async def test_create_path_skip_on_second_content_too_large(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Second content_too_large + no existing note → skip + count + log."""
        import logging

        fake_lithos_server.write_responses.extend(
            [
                write_error_json("content_too_large"),
                write_error_json("content_too_large"),
            ]
        )
        # No existing note: cache_lookup returns miss (default).
        client = LithosClient(url=fake_lithos_url)
        try:
            with caplog.at_level(logging.WARNING):
                result = await client.write_note(
                    title="Huge Paper",
                    content=_CONTENT_WITH_TIERS,
                    path="papers/arxiv/2026/03",
                    source_url="https://arxiv.org/abs/2601.50002",
                    tags=["profile:ml-research"],
                    confidence=0.9,
                )

            # Status indicates skipped for counter.
            assert result.status == "content_too_large_skipped"
            assert result.detail == "create_path"
            assert result.source_url == ("https://arxiv.org/abs/2601.50002")

            # Exactly 2 write attempts (original + Tier-2-trimmed retry).
            write_calls = [
                c for c in fake_lithos_server.calls if c[0] == "lithos_write"
            ]
            assert len(write_calls) == 2

            # cache_lookup was called to check for existing note.
            lookup_calls = [
                c for c in fake_lithos_server.calls if c[0] == "lithos_cache_lookup"
            ]
            assert len(lookup_calls) == 1

            # Warning logged with source_url.
            assert "content_too_large" in caplog.text
            assert "2601.50002" in caplog.text
        finally:
            await client.close()

    async def test_create_path_when_lookup_returns_neighbour(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """Lithos e4300784: a semantic neighbour is not an existing note.

        The second content_too_large must take the create-path skip, not
        the repair path (which would write a Tier-1-only note).
        """
        fake_lithos_server.write_responses.extend(
            [
                write_error_json("content_too_large"),
                write_error_json("content_too_large"),
            ]
        )
        fake_lithos_server.cache_lookup_responses.append(
            cache_hit_json(
                "https://arxiv.org/abs/2401.00001", note_id="other", match=None
            )
        )
        client = LithosClient(url=fake_lithos_url)
        try:
            result = await client.write_note(
                title="Huge Paper",
                content=_CONTENT_WITH_TIERS,
                path="papers/arxiv/2026/03",
                source_url="https://arxiv.org/abs/2601.50003",
                tags=["profile:ml-research"],
                confidence=0.9,
            )
        finally:
            await client.close()

        assert result.status == "content_too_large_skipped"
        assert result.detail == "create_path"
        write_calls = [c for c in fake_lithos_server.calls if c[0] == "lithos_write"]
        assert len(write_calls) == 2

    async def test_create_path_no_note_persisted(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """Create path: no degraded placeholder note is invented."""
        fake_lithos_server.write_responses.extend(
            [
                write_error_json("content_too_large"),
                write_error_json("content_too_large"),
            ]
        )
        client = LithosClient(url=fake_lithos_url)
        try:
            result = await client.write_note(
                title="Giant Paper",
                content=_CONTENT_WITH_TIERS,
                path="papers/arxiv/2026/03",
                source_url="https://arxiv.org/abs/2601.50003",
                tags=["profile:ml-research"],
                confidence=0.9,
            )
            assert result.status == "content_too_large_skipped"

            # Only 2 lithos_write calls — no third "placeholder" write.
            write_calls = [
                c for c in fake_lithos_server.calls if c[0] == "lithos_write"
            ]
            assert len(write_calls) == 2
        finally:
            await client.close()


# ── Write envelopes — content_too_large repair path (§9.7, AC-05-F) ─


class TestWriteEnvelopeContentTooLargeRepairPath:
    """``content_too_large`` repair path: Tier-1-only retry + repair-needed tag."""

    async def test_repair_path_tier1_retry_succeeds(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """Repair path: Tier-1-only retry succeeds.

        Second content_too_large with existing note triggers
        repair-path Tier-1-only retry.  Asserts repair-needed
        tag present and existing tags preserved (AC-05-F).
        """

        # 1st write → content_too_large
        # 2nd write (Tier 2 dropped) → content_too_large
        # 3rd write (Tier 1 only, repair) → updated
        fake_lithos_server.write_responses.extend(
            [
                write_error_json("content_too_large"),
                write_error_json("content_too_large"),
                '{"status": "updated"}',
            ]
        )
        # cache_lookup returns hit → existing note found (repair path).
        # Existing rejection guards a *different* profile so the canonical
        # merge contract (FR-NOTE-6) preserves profile:ml-research.
        fake_lithos_server.cache_lookup_responses.append(
            cache_hit_json(
                "https://arxiv.org/abs/2601.60001",
                note_id="note-repair-001",
                tags=[
                    "profile:ml-research",
                    "user-custom-tag",
                    "influx:rejected:robotics",
                ],
            )
        )
        client = LithosClient(url=fake_lithos_url)
        try:
            result = await client.write_note(
                title="Large Paper",
                content=_CONTENT_WITH_TIERS,
                path="papers/arxiv/2026/03",
                source_url="https://arxiv.org/abs/2601.60001",
                tags=["profile:ml-research", "source:arxiv"],
                confidence=0.9,
            )
            assert result.status == "updated"

            write_calls = [
                c for c in fake_lithos_server.calls if c[0] == "lithos_write"
            ]
            # 3 writes: original, Tier-2-dropped retry, Tier-1-only repair.
            assert len(write_calls) == 3

            # First call has full content.
            assert "## Full Text" in write_calls[0][1]["content"]
            # Second call has Tier 2 dropped, Tier 3 kept.
            assert "## Full Text" not in write_calls[1][1]["content"]
            assert "## Claims" in write_calls[1][1]["content"]

            # Third call (repair): Tier 1 only — no Tier 2 or Tier 3.
            repair_payload = write_calls[2][1]
            repair_content = repair_payload["content"]
            assert "## Full Text" not in repair_content
            assert "## Claims" not in repair_content
            assert "## Datasets & Benchmarks" not in repair_content
            assert "## Builds On" not in repair_content
            assert "## Open Questions" not in repair_content
            # Tier 1 content preserved.
            assert "Transformer paper" in repair_content

            # influx:repair-needed tag present.
            repair_tags = repair_payload["tags"]
            assert "influx:repair-needed" in repair_tags
            # Existing tags preserved via canonical merge (FR-NOTE-5/6/7/8).
            assert "profile:ml-research" in repair_tags
            assert "source:arxiv" in repair_tags
            assert "user-custom-tag" in repair_tags
            assert "influx:rejected:robotics" in repair_tags
        finally:
            await client.close()

    async def test_repair_path_tier1_fails_leaves_existing_untouched(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Repair path Tier-1 also too large.

        Existing note untouched, counter incremented, no abort,
        updated_at unchanged (AC-05-F repair path).
        """
        import logging

        # 1st write → content_too_large
        # 2nd write (Tier 2 dropped) → content_too_large
        # 3rd write (Tier 1 only, repair) → content_too_large
        fake_lithos_server.write_responses.extend(
            [
                write_error_json("content_too_large"),
                write_error_json("content_too_large"),
                write_error_json("content_too_large"),
            ]
        )
        # cache_lookup returns hit → existing note found (repair path).
        fake_lithos_server.cache_lookup_responses.append(
            cache_hit_json(
                "https://arxiv.org/abs/2601.60002",
                note_id="note-repair-002",
                tags=["profile:ml-research"],
            )
        )
        client = LithosClient(url=fake_lithos_url)
        try:
            with caplog.at_level(logging.WARNING):
                result = await client.write_note(
                    title="Enormous Paper",
                    content=_CONTENT_WITH_TIERS,
                    path="papers/arxiv/2026/03",
                    source_url="https://arxiv.org/abs/2601.60002",
                    tags=["profile:ml-research"],
                    confidence=0.9,
                )

            # Status indicates skipped with repair-path detail.
            assert result.status == "content_too_large_skipped"
            assert result.detail == "repair_path_tier1_failed"
            assert result.source_url == ("https://arxiv.org/abs/2601.60002")

            # Exactly 3 write attempts (original + Tier-2 retry + Tier-1 repair).
            write_calls = [
                c for c in fake_lithos_server.calls if c[0] == "lithos_write"
            ]
            assert len(write_calls) == 3

            # No further writes after the third failure — existing note untouched.
            # (No 4th "overwrite" or "placeholder" call.)

            # Warning logged with source_url.
            assert "content_too_large" in caplog.text
            assert "2601.60002" in caplog.text
            assert "repair path" in caplog.text.lower()
        finally:
            await client.close()


# ── Feedback ingestion (FR-FB-1..3, AC-05-H) ─────────────────────


class TestFeedbackFetch:
    """Feedback-fetch helper via lithos_list (FR-FB-1, FR-FB-2)."""

    async def test_fetch_rejection_titles_happy_path(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """3 rejection items with titles → 3 titles returned."""
        import json as _json

        fake_lithos_server.list_responses.append(
            _json.dumps(
                {
                    "items": [
                        {"id": "r1", "title": "Bad Paper A"},
                        {"id": "r2", "title": "Bad Paper B"},
                        {"id": "r3", "title": "Bad Paper C"},
                    ]
                }
            )
        )
        client = LithosClient(url=fake_lithos_url)
        try:
            titles = await fetch_rejection_titles(
                client,
                profile="ml-research",
                limit=20,
            )
            assert titles == [
                "Bad Paper A",
                "Bad Paper B",
                "Bad Paper C",
            ]
            # Verify correct lithos_list call was made.
            list_calls = [c for c in fake_lithos_server.calls if c[0] == "lithos_list"]
            assert len(list_calls) == 1
            assert list_calls[0][1]["tags"] == ["influx:rejected:ml-research"]
            assert list_calls[0][1]["limit"] == 20
        finally:
            await client.close()

    async def test_fetch_titles_fallback_to_read(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """Item without title triggers lithos_read fallback (FR-FB-2)."""
        import json as _json

        fake_lithos_server.list_responses.append(
            _json.dumps(
                {
                    "items": [
                        {"id": "r1", "title": "Has Title"},
                        {"id": "r2"},  # no title
                    ]
                }
            )
        )
        fake_lithos_server.read_responses.append(
            _json.dumps(
                {
                    "id": "r2",
                    "title": "Fetched Via Read",
                    "content": "",
                    "tags": [],
                    "version": 1,
                }
            )
        )
        client = LithosClient(url=fake_lithos_url)
        try:
            titles = await fetch_rejection_titles(
                client,
                profile="ai",
                limit=10,
            )
            assert titles == ["Has Title", "Fetched Via Read"]
            # Verify lithos_read was called for the missing-title item.
            read_calls = [c for c in fake_lithos_server.calls if c[0] == "lithos_read"]
            assert len(read_calls) == 1
            assert read_calls[0][1]["id"] == "r2"
        finally:
            await client.close()

    async def test_fetch_titles_empty_result(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """Empty lithos_list response → empty titles list."""
        import json as _json

        fake_lithos_server.list_responses.append(_json.dumps({"items": []}))
        client = LithosClient(url=fake_lithos_url)
        try:
            titles = await fetch_rejection_titles(
                client,
                profile="ai",
                limit=20,
            )
            assert titles == []
        finally:
            await client.close()

    async def test_build_negative_examples_block_seam(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """AC-05-H (seam): 3 rejection items → formatted block via seam."""
        import json as _json

        fake_lithos_server.list_responses.append(
            _json.dumps(
                {
                    "items": [
                        {"id": "r1", "title": "Bad Paper A"},
                        {"id": "r2", "title": "Bad Paper B"},
                        {"id": "r3", "title": "Bad Paper C"},
                    ]
                }
            )
        )
        client = LithosClient(url=fake_lithos_url)
        try:
            block = await build_negative_examples_block(
                client,
                profile="ml-research",
                limit=20,
                max_title_chars=200,
            )
            expected = (
                '- "Bad Paper A" (rejected)\n'
                '- "Bad Paper B" (rejected)\n'
                '- "Bad Paper C" (rejected)'
            )
            assert block == expected
        finally:
            await client.close()


class TestFeedbackTagIntegrity:
    """Influx never synthesizes ``influx:rejected:<profile>`` (FR-FB-3).

    Verifies behaviorally that Influx's write wrappers do not
    introduce new ``influx:rejected:<profile>`` tags; they are
    authored solely by Lens.
    """

    async def test_write_does_not_synthesize_rejected_tag(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """A normal write never introduces an influx:rejected:* tag."""
        client = LithosClient(url=fake_lithos_url)
        try:
            await client.write_note(
                title="Good Paper",
                content="# Summary\nGreat paper.",
                path="papers/arxiv/2026/04",
                source_url="https://arxiv.org/abs/2601.99999",
                tags=[
                    "profile:ml-research",
                    "arxiv-id:2601.99999",
                    "source:arxiv",
                ],
                confidence=0.85,
            )
            write_calls = [
                c for c in fake_lithos_server.calls if c[0] == "lithos_write"
            ]
            assert len(write_calls) == 1
            written_tags = write_calls[0][1]["tags"]
            # No influx:rejected:* tag synthesized by Influx.
            assert not any(t.startswith("influx:rejected:") for t in written_tags)
        finally:
            await client.close()

    async def test_tag_merge_preserves_existing_rejected_tag(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """A multi-profile merge preserves the note's existing rejected tags."""
        fake_lithos_server.write_responses.extend(
            [
                duplicate_json("note-rejected-001"),
                write_ok_json("note-rejected-001", status="updated"),
            ]
        )
        fake_lithos_server.read_responses.append(
            read_note_json(
                "note-rejected-001",
                title=_MERGE_TITLE,
                content=_merge_note("ml-research", 8),
                tags=[
                    *_MERGE_BASE_TAGS,
                    "profile:ml-research",
                    "influx:rejected:robotics",
                ],
                version=2,
            )
        )

        result = await _write_incoming(fake_lithos_url, profile="nlp")

        assert result.status == "updated"
        write_calls = _writes(fake_lithos_server)
        # 2 writes: the create that came back duplicate + the merge update.
        assert len(write_calls) == 2
        retry_tags = write_calls[1]["tags"]
        assert "influx:rejected:robotics" in retry_tags
        assert not any(
            t.startswith("influx:rejected:") and t != "influx:rejected:robotics"
            for t in retry_tags
        )

    async def test_richer_merge_replaces_stale_influx_owned_tags(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """Stale Influx-owned tags are replaced when the incoming body wins.

        FR-NOTE-5: Influx-owned prefix tags describe the body; when the
        merge takes the richer incoming body, the canonical
        :func:`influx.notes.merge_tags` contract replaces them.
        """
        fake_lithos_server.write_responses.extend(
            [
                duplicate_json("note-stale-001"),
                write_ok_json("note-stale-001", status="updated"),
            ]
        )
        fake_lithos_server.read_responses.append(
            read_note_json(
                "note-stale-001",
                title=_MERGE_TITLE,
                content=_merge_note("ml-research", 7),
                tags=[
                    "ingested-by:influx",
                    "source:rss",
                    "arxiv-id:old.0001",
                    "profile:ml-research",
                    "user-custom-tag",
                ],
                version=4,
            )
        )

        result = await _write_incoming(
            fake_lithos_url,
            profile="ml-research",
            score=9,
            full_text="Body.",
            extra_tags=("arxiv-id:2601.11111", "full-text"),
        )

        assert result.status == "updated"
        retry_tags = _writes(fake_lithos_server)[1]["tags"]
        assert "source:arxiv" in retry_tags
        assert "arxiv-id:2601.11111" in retry_tags
        assert "source:rss" not in retry_tags
        assert "arxiv-id:old.0001" not in retry_tags
        assert "user-custom-tag" in retry_tags
        assert "profile:ml-research" in retry_tags

    async def test_rejection_guard_blocks_profile_on_merge(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """Rejection guard: ``influx:rejected:<p>`` blocks ``profile:<p>``.

        FR-NOTE-6: a rejected profile on the existing note is never re-added
        by a merge — not even when the merge rewrites the body.
        """
        fake_lithos_server.write_responses.extend(
            [
                duplicate_json("note-reject-002"),
                write_ok_json("note-reject-002", status="updated"),
            ]
        )
        fake_lithos_server.read_responses.append(
            read_note_json(
                "note-reject-002",
                title=_MERGE_TITLE,
                content=_merge_note("robotics", 6),
                tags=[
                    *_MERGE_BASE_TAGS,
                    "profile:robotics",
                    "influx:rejected:robotics",
                ],
            )
        )

        await _write_incoming(
            fake_lithos_url,
            profile="robotics",
            score=9,
            full_text="Body.",
            extra_tags=("full-text",),
        )

        retry_tags = _writes(fake_lithos_server)[1]["tags"]
        assert "profile:robotics" not in retry_tags
        assert "influx:rejected:robotics" in retry_tags
        assert "source:arxiv" in retry_tags

    async def test_rejected_profile_alone_writes_nothing(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """A rejected profile re-seeing the note has nothing to merge."""
        fake_lithos_server.write_responses.append(duplicate_json("note-reject-003"))
        fake_lithos_server.read_responses.append(
            read_note_json(
                "note-reject-003",
                title=_MERGE_TITLE,
                content=_merge_note("ml-research", 8),
                tags=[
                    *_MERGE_BASE_TAGS,
                    "profile:ml-research",
                    "influx:rejected:robotics",
                ],
            )
        )

        result = await _write_incoming(fake_lithos_url, profile="robotics")

        assert result.status == "duplicate"
        assert len(_writes(fake_lithos_server)) == 1


# ── Inspector pre-check: list_archive_terminal_arxiv_ids (issue #14) ─


class TestListArchiveTerminalArxivIds:
    """``list_archive_terminal_arxiv_ids`` returns the set of arxiv-ids
    whose Lithos notes are tagged ``influx:archive-terminal`` for a
    given profile.  Used by ``_run_profile_body`` to populate the
    ``current_archive_terminal_arxiv_ids`` contextvar so the inspector
    can short-circuit ``download_archive`` for permanently-unfetchable
    papers (issue #14).
    """

    async def test_extracts_arxiv_ids_from_tags(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        import json as _json

        # Fake server returns two terminal-tagged notes.  Only the
        # ``arxiv-id:`` tag is parsed; other tags are ignored.
        fake_lithos_server.list_responses.append(
            _json.dumps(
                {
                    "items": [
                        {
                            "id": "n1",
                            "title": "Big paper 1",
                            "tags": [
                                "profile:ai-robotics",
                                "arxiv-id:2604.27929",
                                "influx:archive-missing",
                                "influx:archive-terminal",
                            ],
                        },
                        {
                            "id": "n2",
                            "title": "Big paper 2",
                            "tags": [
                                "profile:ai-robotics",
                                "arxiv-id:2604.27792",
                                "influx:archive-terminal",
                            ],
                        },
                    ]
                }
            )
        )

        client = LithosClient(url=fake_lithos_url)
        try:
            result = await client.list_archive_terminal_arxiv_ids(profile="ai-robotics")
        finally:
            await client.close()

        assert result == frozenset({"2604.27929", "2604.27792"})
        # Confirm the right tag filter was sent.
        list_calls = [c for c in fake_lithos_server.calls if c[0] == "lithos_list"]
        assert len(list_calls) == 1
        assert list_calls[0][1]["tags"] == [
            "influx:archive-terminal",
            "profile:ai-robotics",
        ]

    async def test_empty_response_returns_empty_set(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        client = LithosClient(url=fake_lithos_url)
        try:
            result = await client.list_archive_terminal_arxiv_ids(profile="ai-robotics")
        finally:
            await client.close()

        # Default fake response is empty items list.
        assert result == frozenset()

    async def test_items_without_arxiv_id_tag_are_skipped(
        self,
        fake_lithos_url: str,
        fake_lithos_server: FakeLithosServer,
        clear_fake_calls: None,
    ) -> None:
        """Notes that happen to be archive-terminal but lack an
        ``arxiv-id:`` tag (e.g. RSS-sourced notes) don't pollute the
        returned set."""
        import json as _json

        fake_lithos_server.list_responses.append(
            _json.dumps(
                {
                    "items": [
                        {
                            "id": "n1",
                            "title": "RSS thing",
                            "tags": [
                                "profile:ai-robotics",
                                "source:rss",
                                "influx:archive-terminal",
                            ],
                        },
                        {
                            "id": "n2",
                            "title": "Arxiv thing",
                            "tags": [
                                "arxiv-id:2604.27929",
                                "influx:archive-terminal",
                            ],
                        },
                    ]
                }
            )
        )

        client = LithosClient(url=fake_lithos_url)
        try:
            result = await client.list_archive_terminal_arxiv_ids(profile="ai-robotics")
        finally:
            await client.close()

        assert result == frozenset({"2604.27929"})
