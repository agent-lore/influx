"""Unit tests for lithos_client — construction-time validation.

The in-process stub (PRD 04) has been replaced by the real SSE-backed
``LithosClient`` wrapper (PRD 05).  Connection-lifecycle tests live in
``tests/contract/test_lithos_client.py``.  LCMA wrapper contract tests
live in ``tests/contract/test_lcma_calls.py`` (PRD 08).
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import mcp.types as mcp_types
import pytest

from influx.errors import ConfigError, LCMAError, LithosError
from influx.lithos_client import LithosClient


class TestLithosClientConstruction:
    """LithosClient validates transport and URL at construction."""

    def test_rejects_non_sse_transport(self) -> None:
        with pytest.raises(ConfigError, match="only 'sse' is supported"):
            LithosClient(url="http://localhost:1234/sse", transport="stdio")

    def test_rejects_empty_url(self) -> None:
        with pytest.raises(ConfigError, match="LITHOS_URL is required"):
            LithosClient(url="")

    def test_accepts_valid_sse_config(self) -> None:
        client = LithosClient(url="http://localhost:1234/sse")
        assert not client.connected


class TestLCMAStubsRemoved:
    """PRD 08 replaced LCMA stubs with real wrappers on LithosClient."""

    def test_no_not_implemented_stubs_remain(self) -> None:
        """``lithos_client`` no longer exports stub functions."""
        import influx.lithos_client as mod

        for name in (
            "lithos_retrieve",
            "lithos_edge_upsert",
            "lithos_task_create",
            "lithos_task_complete",
        ):
            assert not hasattr(mod, name), (
                f"{name} stub should have been removed by PRD 08"
            )

    def test_lcma_methods_exist_on_client(self) -> None:
        """LithosClient exposes async LCMA methods."""
        client = LithosClient(url="http://localhost:1234/sse")
        for method_name in ("retrieve", "edge_upsert", "task_create", "task_complete"):
            assert hasattr(client, method_name), (
                f"LithosClient.{method_name} should exist"
            )


class TestWriteNoteStrictMode:
    """``write_note`` enforces the body-only ``content`` contract (#178).

    Lithos spec §5.1 defines ``content`` as markdown body WITHOUT
    a frontmatter block — ``tags`` / ``source_url`` / ``confidence``
    / ``note_type`` / ``namespace`` are first-class API parameters on
    ``lithos_write``.  A historical renderer bug (resolved by 2026-05-08,
    residue cleaned up in #176/#180) emitted an embedded ``---``-fenced
    frontmatter block at the top of ``content``, which Lithos tolerated
    but caused on-disk duplication and contaminated the lithos-enrich
    entity extraction.  The strict-mode assertion catches a regression
    that re-introduces that shape.
    """

    async def test_rejects_content_starting_with_lf_frontmatter_fence(self) -> None:
        client = LithosClient(url="http://localhost:1234/sse")
        client.call_tool = AsyncMock()  # type: ignore[method-assign]
        with pytest.raises(LithosError, match="frontmatter fence"):
            await client.write_note(
                title="t",
                content="---\nnote_type: summary\n---\n# Title\n",
                path="articles/test/2026/05",
                source_url="https://example.com/a",
                tags=["ingested-by:influx"],
                confidence=1.0,
            )
        # MCP boundary never reached.
        client.call_tool.assert_not_called()

    async def test_rejects_content_starting_with_crlf_frontmatter_fence(self) -> None:
        client = LithosClient(url="http://localhost:1234/sse")
        client.call_tool = AsyncMock()  # type: ignore[method-assign]
        with pytest.raises(LithosError, match="frontmatter fence"):
            await client.write_note(
                title="t",
                content="---\r\nnote_type: summary\r\n---\r\n# Title\r\n",
                path="articles/test/2026/05",
                source_url="https://example.com/a",
                tags=["ingested-by:influx"],
                confidence=1.0,
            )
        client.call_tool.assert_not_called()

    async def test_canonicalises_source_url_at_the_api_boundary(self) -> None:
        # Pre-#178, the renderer normalised source_url inside the rendered
        # frontmatter (FR-MCP-4).  After the frontmatter was removed, the
        # normalisation moved to the ``write_note`` boundary so callers
        # who pass a tracking-param-laden or case-/port-noisy URL still
        # get the canonical form on the MCP wire.  Without this
        # normalisation, Influx's own logs / telemetry / WriteResult
        # would carry the raw URL even though Lithos canonicalises it
        # internally for dedup-map storage, leading to identity drift
        # between Influx and Lithos.
        client = LithosClient(url="http://localhost:1234/sse")
        client.call_tool = AsyncMock(  # type: ignore[method-assign]
            return_value=_tool_result({"status": "created", "id": "note-1"})
        )

        noisy = "https://ArXiv.org:443/abs/2601.12345?utm_source=twitter&utm_id=42"
        result = await client.write_note(
            title="t",
            content="# Title\n\n## Archive\n",
            path="papers/arxiv/2026/01",
            source_url=noisy,
            tags=["ingested-by:influx"],
            confidence=1.0,
        )

        # The MCP call must carry the canonical URL — lowercase host,
        # no default port, no tracking params.
        await_args = client.call_tool.await_args
        assert await_args is not None
        args_dict = await_args.args[1]
        assert args_dict["source_url"] == "https://arxiv.org/abs/2601.12345"
        # And the WriteResult surfaces the canonical form too so any
        # log line / metric tag emitted by the caller stays consistent.
        assert result.source_url == "https://arxiv.org/abs/2601.12345"

    async def test_accepts_body_only_content(self) -> None:
        # The body-only shape produced by the post-#178 renderer must
        # pass the strict-mode check.  Mock the MCP layer just enough
        # to return a clean ``created`` envelope so ``write_note``
        # returns rather than raising.
        client = LithosClient(url="http://localhost:1234/sse")
        client.call_tool = AsyncMock(  # type: ignore[method-assign]
            return_value=_tool_result({"status": "created", "id": "note-1"})
        )

        result = await client.write_note(
            title="t",
            content="# Title\n\n## Archive\n\n## Summary\nText.\n",
            path="articles/test/2026/05",
            source_url="https://example.com/a",
            tags=["ingested-by:influx"],
            confidence=1.0,
        )
        assert result.status == "created"
        client.call_tool.assert_awaited_once()


class TestListNotes:
    """LithosClient.list_notes adapts Influx call shape to current Lithos."""

    async def test_does_not_forward_unsupported_ordering_args(self) -> None:
        client = LithosClient(url="http://localhost:1234/sse")
        client.call_tool = AsyncMock(return_value=object())  # type: ignore[method-assign]

        await client.list_notes(
            tags=["influx:repair-needed", "profile:staging-ai"],
            limit=25,
            order_by="updated_at",
            order="asc",
        )

        client.call_tool.assert_awaited_once_with(
            "lithos_list",
            {"tags": ["influx:repair-needed", "profile:staging-ai"], "limit": 25},
        )


def _tool_result(payload: object, *, is_error: bool = False) -> MagicMock:
    text_content = MagicMock()
    text_content.text = payload if isinstance(payload, str) else json.dumps(payload)
    result = MagicMock()
    result.content = [text_content]
    result.isError = is_error
    return result


class TestDecodedBodies:
    """Centralized decode helpers raise consistent LithosError shapes."""

    async def test_list_notes_body_decodes_json_object(self) -> None:
        client = LithosClient(url="http://localhost:1234/sse")
        client.list_notes = AsyncMock(  # type: ignore[method-assign]
            return_value=_tool_result({"items": [{"id": "note-1"}]})
        )

        body = await client.list_notes_body(tags=["foo"], limit=10)

        assert body == {"items": [{"id": "note-1"}]}

    async def test_list_notes_body_rejects_invalid_json(self) -> None:
        client = LithosClient(url="http://localhost:1234/sse")
        client.list_notes = AsyncMock(  # type: ignore[method-assign]
            return_value=_tool_result("{not-json")
        )

        with pytest.raises(LithosError, match="malformed_tool_response"):
            await client.list_notes_body(tags=["foo"], limit=10)


def _edge_result(payload: dict[str, object]) -> mcp_types.CallToolResult:
    return mcp_types.CallToolResult(
        content=[mcp_types.TextContent(type="text", text=json.dumps(payload))]
    )


class TestEdgeUpsertRefusal:
    """Lithos refuses an edge with its JSON error envelope, not a tool error."""

    async def _upsert(self, payload: dict[str, object]) -> mcp_types.CallToolResult:
        client = LithosClient(url="http://localhost:1234/sse")
        client.call_tool = AsyncMock(  # type: ignore[method-assign]
            return_value=_edge_result(payload)
        )
        return await client.edge_upsert(
            from_id="note-a",
            to_id="note-b",
            type="related_to",
            weight=0.9,
            provenance_actor="influx-lcma-retrieve",
        )

    async def test_refused_edge_raises_lcma_error(self) -> None:
        with pytest.raises(LCMAError, match="call_failed") as exc_info:
            await self._upsert(
                {
                    "status": "error",
                    "code": "agent_not_registered",
                    "message": "Agent 'influx-lcma-retrieve' is not registered.",
                }
            )
        assert exc_info.value.stage == "lithos_edge_upsert"
        assert exc_info.value.detail.startswith("agent_not_registered: ")

    async def test_stored_edge_returns_the_result(self) -> None:
        result = await self._upsert({"status": "ok", "edge_id": "e-1"})
        assert not result.isError


class TestClassifySquatter:
    """#31 squatter-shape dispatch is a pure function — exhaustively cover."""

    def _make_doc(
        self,
        *,
        tags: list[str] | None = None,
        source_url: str | None = None,
        content: str = "",
        title: str = "Some Title",
    ) -> dict[str, object]:
        doc: dict[str, object] = {
            "id": "doc-x",
            "title": title,
            "content": content,
            "tags": list(tags or []),
        }
        if source_url is not None:
            doc["source_url"] = source_url
        return doc

    def test_arxiv_id_match_classifies_as_duplicate(self) -> None:
        from influx.lithos_client import _classify_squatter

        doc = self._make_doc(
            tags=["arxiv-id:2604.28197", "source:arxiv"],
            content="real body text",
        )
        result = _classify_squatter(
            doc,
            squatter_id="doc-x",
            incoming_source_url="https://arxiv.org/abs/2604.28197",
        )
        assert result.kind == "duplicate"
        assert "arxiv-id:2604.28197" in result.reason

    def test_source_url_match_classifies_as_duplicate(self) -> None:
        from influx.lithos_client import _classify_squatter

        doc = self._make_doc(
            tags=["source:rss"],
            source_url="https://example.com/article-x",
            content="real body",
        )
        result = _classify_squatter(
            doc,
            squatter_id="doc-x",
            incoming_source_url="https://example.com/article-x",
        )
        assert result.kind == "duplicate"
        assert "source_url" in result.reason

    def test_empty_residue_classifies_as_reclaimable(self) -> None:
        from influx.lithos_client import _classify_squatter

        doc = self._make_doc(tags=[], content="")
        result = _classify_squatter(
            doc,
            squatter_id="doc-x",
            incoming_source_url="https://arxiv.org/abs/2604.28197",
        )
        assert result.kind == "reclaimable"
        assert "stale residue" in result.reason

    def test_residue_with_any_tag_is_distinct_not_reclaimable(self) -> None:
        """Conservative: a single tag (e.g. an operator-added one) is
        enough to refuse reclaim, even with no source_url and empty body.
        """
        from influx.lithos_client import _classify_squatter

        doc = self._make_doc(tags=["bookmark"], content="")
        result = _classify_squatter(
            doc,
            squatter_id="doc-x",
            incoming_source_url="https://arxiv.org/abs/2604.28197",
        )
        assert result.kind == "distinct"

    def test_residue_with_body_is_distinct_not_reclaimable(self) -> None:
        from influx.lithos_client import _classify_squatter

        doc = self._make_doc(tags=[], content="user notes here")
        result = _classify_squatter(
            doc,
            squatter_id="doc-x",
            incoming_source_url="https://arxiv.org/abs/2604.28197",
        )
        assert result.kind == "distinct"

    def test_different_arxiv_id_classifies_as_distinct(self) -> None:
        """Same slug, different arxiv id = different paper that happens
        to slugify the same.  Suffix retry territory.
        """
        from influx.lithos_client import _classify_squatter

        doc = self._make_doc(
            tags=["arxiv-id:9999.99999"],
            content="real body",
        )
        result = _classify_squatter(
            doc,
            squatter_id="doc-x",
            incoming_source_url="https://arxiv.org/abs/2604.28197",
        )
        assert result.kind == "distinct"

    def test_metadata_nested_tags_are_recognised(self) -> None:
        """Tags can live under ``metadata.tags`` per lithos_read shape;
        the helper must read both top-level and nested.
        """
        from influx.lithos_client import _classify_squatter

        doc = {
            "id": "doc-x",
            "title": "T",
            "content": "real",
            "metadata": {"tags": ["arxiv-id:2604.28197"]},
        }
        result = _classify_squatter(
            doc,
            squatter_id="doc-x",
            incoming_source_url="https://arxiv.org/abs/2604.28197",
        )
        assert result.kind == "duplicate"

    def test_canonical_url_match_classifies_as_duplicate(self) -> None:
        """Issue #148: squatter and incoming URLs differ only in shape
        (scheme case, trailing slash, tracking params) — canonical
        equality must still classify as duplicate.
        """
        from influx.lithos_client import _classify_squatter

        doc = self._make_doc(
            tags=["source:rss"],
            source_url="HTTPS://Example.com/Article-X/?utm_source=feedreader",
            content="real body",
        )
        result = _classify_squatter(
            doc,
            squatter_id="doc-x",
            incoming_source_url="https://example.com/Article-X",
        )
        assert result.kind == "duplicate"
        assert "canonical match" in result.reason

    def test_arxiv_id_extracted_from_squatter_source_url(self) -> None:
        """Issue #148: squatter has no ``arxiv-id:`` tag but its
        ``source_url`` names the same arxiv id — treat as duplicate.
        """
        from influx.lithos_client import _classify_squatter

        doc = self._make_doc(
            tags=["source:arxiv"],
            source_url="https://arxiv.org/abs/2604.28197",
            content="body without arxiv-id tag",
        )
        result = _classify_squatter(
            doc,
            squatter_id="doc-x",
            incoming_source_url="https://arxiv.org/abs/2604.28197",
        )
        assert result.kind == "duplicate"
        assert "arxiv-id:2604.28197" in result.reason

    def test_malformed_url_falls_back_safely(self) -> None:
        """Malformed URLs must not crash the classifier; fall back to
        the exact-equality check.
        """
        from influx.lithos_client import _classify_squatter

        doc = self._make_doc(
            tags=["source:rss"],
            source_url="not a url at all",
            content="real",
        )
        result = _classify_squatter(
            doc,
            squatter_id="doc-x",
            incoming_source_url="https://example.com/article-x",
        )
        # Not exact, not canonical (different shapes) → distinct.
        assert result.kind == "distinct"


class TestExistingIdParsing:
    """``_existing_id_from_detail`` extracts the squatter id from PR-#30 detail."""

    def test_parses_uuid_form(self) -> None:
        from influx.lithos_client import _existing_id_from_detail

        detail = (
            "existing_id=006bbcb8-ee01-4616-aa43-473f292eba0e; "
            "Slug 'omnirobothome-…' already in use"
        )
        assert (
            _existing_id_from_detail(detail) == "006bbcb8-ee01-4616-aa43-473f292eba0e"
        )

    def test_parses_friendly_test_id(self) -> None:
        from influx.lithos_client import _existing_id_from_detail

        assert (
            _existing_id_from_detail("existing_id=doc-test-1; Slug 'x' in use")
            == "doc-test-1"
        )

    def test_returns_none_for_missing(self) -> None:
        from influx.lithos_client import _existing_id_from_detail

        assert _existing_id_from_detail("") is None
        assert _existing_id_from_detail("no id here") is None

    def test_prefers_retry_id_in_issue32_form(self) -> None:
        """Issue #32: when both ids are present, return the retry id."""
        from influx.lithos_client import _existing_id_from_detail

        detail = (
            "first_existing_id=doc-a; first_slug='Title'; "
            "retry_existing_id=doc-b; retry_slug='Title [arXiv 1.2]'"
        )
        assert _existing_id_from_detail(detail) == "doc-b"


class TestUnresolvedDetailFormat:
    """Issue #32: ``_format_unresolved_detail`` enumerates both squatters."""

    def test_includes_both_ids_and_slugs(self) -> None:
        from influx.lithos_client import _format_unresolved_detail

        out = _format_unresolved_detail(
            first_existing_id="doc-a",
            first_slug="Paper",
            retry_existing_id="doc-b",
            retry_slug="Paper [arXiv 1.2]",
            retry_detail="existing_id=doc-b; Slug 'paper-arxiv-1-2' in use",
        )
        assert "first_existing_id=doc-a" in out
        assert "first_slug='Paper'" in out
        assert "retry_existing_id=doc-b" in out
        assert "retry_slug='Paper [arXiv 1.2]'" in out
        # The retry envelope's human-readable message tail is preserved.
        assert "Slug 'paper-arxiv-1-2' in use" in out
        # And not duplicated as a second existing_id.
        assert out.count("existing_id=doc-b") == 1

    def test_emits_placeholder_when_id_missing(self) -> None:
        from influx.lithos_client import _format_unresolved_detail

        out = _format_unresolved_detail(
            first_existing_id=None,
            first_slug="Paper",
            retry_existing_id="doc-b",
            retry_slug="Paper [host]",
            retry_detail="",
        )
        assert "first_existing_id=<missing>" in out
        assert "retry_existing_id=doc-b" in out


class TestReadNoteEnvelopeNormalisation:
    """``read_note`` hoists nested ``metadata.*`` fields to the top level (#187).

    Regression guard for the repair-sweep zombie bug: Lithos returns
    structured fields nested under ``metadata``, but the sweep reads them
    at the top level via ``note.get(...)``.  Without normalisation the
    sweep rewrote notes with empty source_url / path / tags and
    terminalised them as ``influx:source-invalid``.
    """

    def _read_result(self, payload: dict[str, object]) -> MagicMock:
        return _tool_result(payload)

    async def test_hoists_nested_source_url_path_tags(self) -> None:
        """The canonical Lithos shape (fields under ``metadata``) is flattened."""
        client = LithosClient(url="http://localhost:1234/sse")
        client.call_tool = AsyncMock(  # type: ignore[method-assign]
            return_value=self._read_result(
                {
                    "id": "11111111-2222-3333-4444-555555555555",
                    "title": "Retrying vs Resampling in AI Control",
                    "content": "## Summary\n\nBody.\n",
                    "metadata": {
                        "tags": [
                            "profile:ai-foundations",
                            "source:rss",
                            "feed-slug:alignmentforum",
                            "ingested-by:influx",
                            "influx:repair-needed",
                        ],
                        "source_url": "https://www.alignmentforum.org/posts/x/retrying",
                        "path": "articles/rss/2026/05",
                        "confidence": 0.4,
                        "version": 3,
                    },
                }
            )
        )

        note = await client.read_note(note_id="11111111-2222-3333-4444-555555555555")

        # Top-level reads (what the repair sweep performs) now resolve.
        assert note["source_url"] == "https://www.alignmentforum.org/posts/x/retrying"
        assert note["path"] == "articles/rss/2026/05"
        assert "source:rss" in note["tags"]
        assert "profile:ai-foundations" in note["tags"]
        assert note["confidence"] == 0.4
        assert note["version"] == 3

    async def test_present_top_level_value_is_not_clobbered(self) -> None:
        """A non-empty top-level field always wins over the nested copy."""
        client = LithosClient(url="http://localhost:1234/sse")
        client.call_tool = AsyncMock(  # type: ignore[method-assign]
            return_value=self._read_result(
                {
                    "id": "n1",
                    "source_url": "https://top.example/canonical",
                    "tags": ["source:rss"],
                    "metadata": {
                        "source_url": "https://nested.example/stale",
                        "tags": ["source:stale"],
                    },
                }
            )
        )

        note = await client.read_note(note_id="n1")

        assert note["source_url"] == "https://top.example/canonical"
        assert note["tags"] == ["source:rss"]

    async def test_empty_top_level_is_filled_from_metadata(self) -> None:
        """Empty ``""`` / ``[]`` top-level values are treated as missing."""
        client = LithosClient(url="http://localhost:1234/sse")
        client.call_tool = AsyncMock(  # type: ignore[method-assign]
            return_value=self._read_result(
                {
                    "id": "n1",
                    "source_url": "",
                    "tags": [],
                    "metadata": {
                        "source_url": "https://nested.example/real",
                        "tags": ["source:rss"],
                    },
                }
            )
        )

        note = await client.read_note(note_id="n1")

        assert note["source_url"] == "https://nested.example/real"
        assert note["tags"] == ["source:rss"]

    async def test_already_flat_doc_is_unchanged(self) -> None:
        """A response with no ``metadata`` object passes through untouched."""
        client = LithosClient(url="http://localhost:1234/sse")
        client.call_tool = AsyncMock(  # type: ignore[method-assign]
            return_value=self._read_result(
                {
                    "id": "n1",
                    "source_url": "https://example.com/a",
                    "path": "articles/rss/2026/05",
                    "tags": ["source:rss"],
                    "confidence": 0.9,
                }
            )
        )

        note = await client.read_note(note_id="n1")

        assert note["source_url"] == "https://example.com/a"
        assert note["path"] == "articles/rss/2026/05"
        assert note["tags"] == ["source:rss"]
        assert note["confidence"] == 0.9

    async def test_zero_confidence_top_level_preserved(self) -> None:
        """A legitimate ``confidence: 0.0`` is not treated as empty."""
        client = LithosClient(url="http://localhost:1234/sse")
        client.call_tool = AsyncMock(  # type: ignore[method-assign]
            return_value=self._read_result(
                {
                    "id": "n1",
                    "confidence": 0.0,
                    "metadata": {"confidence": 0.7},
                }
            )
        )

        note = await client.read_note(note_id="n1")

        assert note["confidence"] == 0.0

    async def test_zero_confidence_hoisted_from_metadata(self) -> None:
        """A nested ``confidence: 0.0`` IS hoisted when top-level is absent."""
        client = LithosClient(url="http://localhost:1234/sse")
        client.call_tool = AsyncMock(  # type: ignore[method-assign]
            return_value=self._read_result(
                {"id": "n1", "metadata": {"confidence": 0.0}}
            )
        )

        note = await client.read_note(note_id="n1")

        assert note["confidence"] == 0.0

    async def test_metadata_not_a_dict_is_noop(self) -> None:
        """A non-dict ``metadata`` value is ignored (no crash, no hoist)."""
        client = LithosClient(url="http://localhost:1234/sse")
        client.call_tool = AsyncMock(  # type: ignore[method-assign]
            return_value=self._read_result(
                {"id": "n1", "source_url": "https://example.com/a", "metadata": None}
            )
        )

        note = await client.read_note(note_id="n1")

        assert note["source_url"] == "https://example.com/a"

    async def test_schema_violating_nested_type_not_hoisted(self) -> None:
        """A nested value of the wrong type is NOT hoisted (mirrors the
        isinstance guards in _doc_tags/_doc_source_url) — prevents a stray
        ``metadata.tags`` string being list()'d into character-garbage.
        """
        client = LithosClient(url="http://localhost:1234/sse")
        client.call_tool = AsyncMock(  # type: ignore[method-assign]
            return_value=self._read_result(
                {
                    "id": "n1",
                    "tags": [],
                    "metadata": {"tags": "not-a-list", "source_url": 12345},
                }
            )
        )

        note = await client.read_note(note_id="n1")

        # Wrong-typed nested values are skipped; top-level stays empty/absent.
        assert note["tags"] == []
        assert note.get("source_url") in (None, "")

    async def test_hoisted_tags_do_not_alias_metadata(self) -> None:
        """The hoisted top-level ``tags`` is a copy, not the metadata list."""
        client = LithosClient(url="http://localhost:1234/sse")
        client.call_tool = AsyncMock(  # type: ignore[method-assign]
            return_value=self._read_result(
                {"id": "n1", "metadata": {"tags": ["source:rss"]}}
            )
        )

        note = await client.read_note(note_id="n1")
        note["tags"].append("mutated")

        assert note["metadata"]["tags"] == ["source:rss"]


class TestEnsureConnectedNormalisesConnectionErrors:
    """A transport/connection failure is normalised to LithosError (#231).

    When Lithos is unreachable the SSE TaskGroup raises an
    ``ExceptionGroup`` wrapping a connect error.  Left raw, it escaped
    the fire-and-forget inbox tick (which catches ``LithosError`` /
    ``LCMAError``) as an unretrieved task exception.  ``_ensure_connected``
    now wraps it so every caller has one typed failure path.
    """

    @staticmethod
    def _boom_cm(exc: BaseException):
        class _CM:
            async def __aenter__(self) -> object:
                raise exc

            async def __aexit__(self, *_a: object) -> bool:
                return False

        return lambda _url: _CM()

    async def test_exception_group_connect_error_wrapped(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = LithosClient(url="http://localhost:1234/sse")
        eg = ExceptionGroup(
            "unhandled errors in a TaskGroup",
            [ConnectionError("All connection attempts failed")],
        )
        monkeypatch.setattr("influx.lithos_client.sse_client", self._boom_cm(eg))
        with pytest.raises(LithosError) as ei:
            await client._ensure_connected()
        assert ei.value.operation == "connect"
        assert "could not connect to Lithos" in ei.value.detail

    async def test_bare_connection_error_wrapped(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = LithosClient(url="http://localhost:1234/sse")
        monkeypatch.setattr(
            "influx.lithos_client.sse_client",
            self._boom_cm(ConnectionError("connection refused")),
        )
        with pytest.raises(LithosError):
            await client._ensure_connected()

    async def test_already_typed_lithos_error_not_rewrapped(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = LithosClient(url="http://localhost:1234/sse")
        sentinel = LithosError("already_typed", operation="prior")
        monkeypatch.setattr("influx.lithos_client.sse_client", self._boom_cm(sentinel))
        with pytest.raises(LithosError) as ei:
            await client._ensure_connected()
        assert ei.value is sentinel

    async def test_cancelled_error_propagates(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import asyncio

        client = LithosClient(url="http://localhost:1234/sse")
        monkeypatch.setattr(
            "influx.lithos_client.sse_client",
            self._boom_cm(asyncio.CancelledError()),
        )
        with pytest.raises(asyncio.CancelledError):
            await client._ensure_connected()
