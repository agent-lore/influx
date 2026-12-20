"""Lithos MCP client wrapper — SSE transport (PRD 05).

Provides a lazy-connecting SSE-backed client for Lithos tool calls.
The connection is established on first tool-call use and reused for
the duration of the run (FR-MCP-2).

``LITHOS_MCP_TRANSPORT=sse`` is the only supported transport in v1;
any other value raises ``ConfigError`` before a connection is
attempted (FR-MCP-1).
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import re
from collections.abc import Mapping, Sequence
from contextlib import AsyncExitStack
from typing import Any
from urllib.parse import urlparse

from mcp import types as mcp_types
from mcp.client.session import ClientSession
from mcp.client.sse import sse_client
from mcp.shared.exceptions import McpError

from influx.canonical_note import (
    drop_tier2,
    drop_tier2_and_tier3,
)
from influx.dedup import (
    arxiv_id_from_url,
    cache_hit_document,
    compose_dedup_query,
    same_source_reason,
    verify_cache_hit,
)
from influx.errors import ConfigError, LCMAError, LithosError
from influx.note_merge import MergedNote, merge_into_existing
from influx.notes import (
    merge_tags as _canonical_merge_tags,
)
from influx.urls import safe_normalise_url

__all__ = ["LithosClient", "WriteResult"]

# Substrings that indicate the MCP server is reporting an unsupported /
# unregistered tool (vs. a runtime error inside a registered tool).
# FastMCP returns "Unknown tool: <name>"; lowlevel JSON-RPC uses
# "Method not found".  Match case-insensitively to be robust against
# minor server-side wording differences.
_UNKNOWN_TOOL_MARKERS: tuple[str, ...] = (
    "unknown tool",
    "method not found",
    "tool not found",
    "no such tool",
)


def _is_unknown_tool_message(message: str | None) -> bool:
    """Return ``True`` when *message* indicates an unsupported tool."""
    if not message:
        return False
    lowered = message.lower()
    return any(marker in lowered for marker in _UNKNOWN_TOOL_MARKERS)


def _first_non_empty_str(body: Mapping[str, Any], keys: tuple[str, ...]) -> str:
    """Return the first non-empty string value among *keys* in *body*."""
    for key in keys:
        value = body.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


# ``lithos_write`` outcomes Lithos reports through its standard error
# envelope ``{"status": "error", "code", "message"}`` instead of as a
# top-level ``status`` (lithos ``tools/notes.py``).
_ERROR_CODE_STATUSES = frozenset({"invalid_input", "content_too_large"})


def write_status(body: Mapping[str, Any]) -> str:
    """Return the outcome of a decoded ``lithos_write`` response.

    Lithos puts ``created`` / ``updated`` / ``duplicate`` /
    ``slug_collision`` / ``path_collision`` / ``version_conflict`` in
    ``status``, but reports ``invalid_input`` and ``content_too_large`` as
    ``{"status": "error", "code": <outcome>}``.  This folds both into one
    string so callers branch on the outcome, not the envelope.
    """
    status = body.get("status")
    code = body.get("code")
    if status == "error" and code in _ERROR_CODE_STATUSES:
        return str(code)
    return status if isinstance(status, str) else ""


@dataclasses.dataclass(frozen=True)
class WriteResult:
    """Result of a ``write_note`` call after envelope handling (FR-MCP-7).

    *status*: ``"created"`` / ``"updated"`` for success (``updated`` is
    also a multi-profile merge into an existing note), ``"duplicate"``
    for an already-ingested item with nothing to merge (caller
    increments ``dedup_skipped``),
    ``"invalid_input"`` for a malformed payload (logged + skipped),
    ``"slug_collision"`` when both retries exhausted (logged + skipped),
    ``"version_conflict"`` when the merge update lost the race twice
    (logged + skipped),
    ``"content_too_large_skipped"`` when content_too_large exhausted
    all trimming retries (logged + counted + skipped).

    *note_id* carries the Lithos note id (the envelope's ``id``) on
    successful ``created`` / ``updated`` outcomes so the LCMA layer can
    wire it as the ``source_note_id`` on subsequent ``edge_upsert``
    calls (PRD 08 graph wiring).  On ``duplicate`` / ``version_conflict``
    it names the existing note Lithos matched, when known.
    """

    status: str
    source_url: str
    detail: str = ""
    note_id: str = ""


# ── Pure helpers ────────────────────────────────────────────────────

# Matcher for parsing ``existing_id=<id>`` out of the slug_collision
# diagnostic.  Lithos returns UUIDs in production (``[0-9a-f-]+``) but
# tests use friendlier ids like ``doc-dup-1``; accept anything up to a
# whitespace, semicolon, or comma terminator.
_EXISTING_ID_RE = re.compile(r"existing_id=([^\s;,]+)")


def _extract_slug_suffix(source_url: str) -> str:
    """Compute disambiguating title suffix for slug_collision retry.

    arXiv URLs get `` [arXiv <id>]``; inbox local-PDF synthetic URLs
    (``inbox-pdf:sha256:…``, which have no host) get `` [inbox-pdf]``;
    all others get `` [<host>]`` (FR-MCP-7, AC-05-D; inbox §13.3).
    """
    arxiv_id = arxiv_id_from_url(source_url)
    if arxiv_id:
        return f" [arXiv {arxiv_id}]"
    if source_url.startswith("inbox-pdf:"):
        return " [inbox-pdf]"
    host = urlparse(source_url).hostname or urlparse(source_url).netloc
    return f" [{host}]"


def _item_dedup_query(title: str, abstract_or_summary: str | None) -> str:
    """Compose the FR-MCP-3 item query, rejecting an empty *title* before any RPC."""
    if not title:
        raise LithosError(
            "missing_lookup_arg",
            operation="cache_lookup",
            detail="title is required",
        )
    return compose_dedup_query(title, abstract_or_summary)


def _existing_id_from_detail(detail: str) -> str | None:
    """Parse ``existing_id=<uuid>`` out of a slug_collision detail string (#30).

    Tolerates both the original single-attempt shape
    ``existing_id=<id>; ...`` and the issue-#32 enriched form
    ``first_existing_id=<A>; ...; retry_existing_id=<B>; ...`` —
    in the latter case the retry id wins because it is the squatter
    that ultimately blocked the write.
    """
    if not detail:
        return None
    # Prefer the retry id when the issue-#32 enriched form is present.
    retry = re.search(r"retry_existing_id=([^\s;,]+)", detail)
    if retry:
        return retry.group(1)
    m = _EXISTING_ID_RE.search(detail)
    return m.group(1) if m else None


def _format_unresolved_detail(
    *,
    first_existing_id: str | None,
    first_slug: str,
    retry_existing_id: str | None,
    retry_slug: str,
    retry_detail: str,
) -> str:
    """Build the issue-#32 detail string enumerating BOTH squatters.

    Format::

        first_existing_id=<A>; first_slug='<unsuffixed>';
        retry_existing_id=<B>; retry_slug='<suffixed>'; <retry message>

    The retry envelope's human-readable ``message`` (everything after
    ``existing_id=...; `` in *retry_detail*) is appended verbatim so the
    operator-facing WARNING still carries Lithos's own diagnostic.
    Either id may be missing on older Lithos response shapes — emit
    ``<missing>`` rather than dropping the field so downstream parsers
    see a stable schema.
    """
    parts: list[str] = [
        f"first_existing_id={first_existing_id or '<missing>'}",
        f"first_slug='{first_slug}'",
        f"retry_existing_id={retry_existing_id or '<missing>'}",
        f"retry_slug='{retry_slug}'",
    ]
    # Strip the leading ``existing_id=<id>; `` from retry_detail so the
    # tail is just Lithos's message, avoiding a duplicated existing_id.
    tail = retry_detail
    if tail.startswith("existing_id="):
        sep = tail.find("; ")
        tail = tail[sep + 2 :] if sep != -1 else ""
    if tail:
        parts.append(tail)
    return "; ".join(parts)


# Every Influx-authored note carries this tag (FR-RES-6); the multi-profile
# merge only ever rewrites notes that do.
_INFLUX_AUTHOR_TAG = "ingested-by:influx"


def _doc_confidence(doc: Mapping[str, Any]) -> float:
    """A read doc's ``confidence`` (hoisted by ``read_note``), else 0.0."""
    value = doc.get("confidence")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return 0.0


def _merge_skipped(duplicate: WriteResult, reason: str) -> WriteResult:
    """*duplicate* with why no merge was written appended to its detail."""
    detail = f"{duplicate.detail}; {reason}" if duplicate.detail else reason
    return dataclasses.replace(duplicate, detail=detail)


def _doc_tags(doc: dict[str, Any]) -> list[str]:
    """Extract the tag list from a ``lithos_read`` response.

    Tags live under ``metadata`` in the canonical envelope but some
    code paths (and the diagnose-script preview) read them at the top
    level — be tolerant of both shapes.

    Note: docs obtained via :meth:`LithosClient.read_note` are already
    flattened by :func:`_normalise_read_envelope` (#187), so for those the
    top-level branch hits first.  The ``metadata`` fallback here still
    guards any direct caller that passes a raw, un-normalised envelope.
    """
    direct = doc.get("tags")
    if isinstance(direct, list):
        return [str(t) for t in direct]
    meta = doc.get("metadata")
    if isinstance(meta, dict):
        nested = meta.get("tags")
        if isinstance(nested, list):
            return [str(t) for t in nested]
    return []


def _doc_source_url(doc: dict[str, Any]) -> str | None:
    """Extract source_url from a ``lithos_read`` response (top-level or metadata)."""
    direct = doc.get("source_url")
    if isinstance(direct, str) and direct:
        return direct
    meta = doc.get("metadata")
    if isinstance(meta, dict):
        nested = meta.get("source_url")
        if isinstance(nested, str) and nested:
            return nested
    return None


# Structured fields that Lithos returns nested under ``metadata`` in a
# ``lithos_read`` response but that Influx reads at the top level — most
# importantly the repair sweep (``influx.repair``), which builds its
# rewrite args from ``note.get("source_url")`` / ``note.get("path")`` /
# ``note.get("tags")``.  Issue #187: when these stayed nested, each sweep
# pass rewrote a repair-needed note with empty source_url / path / tags,
# progressively stripping it into an ``influx:source-invalid`` zombie.
#
# Each entry maps the field to its expected JSON type — a schema-violating
# nested value (e.g. ``metadata.tags`` as a string) is NOT hoisted, mirroring
# the ``isinstance`` guards in ``_doc_tags`` / ``_doc_source_url`` so callers
# that apply ``list(...)`` to a hoisted value can never iterate a stray
# string into character-garbage tags.
_READ_ENVELOPE_FIELD_TYPES: dict[str, type | tuple[type, ...]] = {
    "tags": list,
    "source_url": str,
    "path": str,
    "confidence": (int, float),
    "note_type": str,
    "namespace": str,
    "version": int,
    "author": str,
}


def _normalise_read_envelope(doc: dict[str, Any]) -> dict[str, Any]:
    """Hoist nested ``metadata.*`` fields to the top level of a read doc (#187).

    For each allow-listed field, copy ``metadata[field]`` to the top
    level **only when the top-level value is missing or empty AND the
    nested value has the expected type** — a present, non-empty top-level
    value always wins, so this never clobbers real data and is a no-op on
    already-flat docs.  "Empty" means ``None`` / ``""`` / ``[]`` only, so a
    legitimate ``confidence: 0.0`` or ``version: 0`` is preserved, while an
    empty ``tags: []`` or ``source_url: ""`` is correctly replaced from
    ``metadata``.  List values are copied so the hoisted top-level field
    does not alias ``metadata[field]``.  Mutates and returns *doc* for
    caller convenience.
    """
    meta = doc.get("metadata")
    if not isinstance(meta, dict):
        return doc
    for field, expected in _READ_ENVELOPE_FIELD_TYPES.items():
        if doc.get(field) not in (None, "", []):
            continue  # a present, non-empty top-level value always wins
        value = meta.get(field)
        if field not in meta or not isinstance(value, expected):
            continue  # absent, or schema-violating nested type — skip
        # Copy lists so the hoisted value doesn't alias metadata[field].
        doc[field] = list(value) if isinstance(value, list) else value
    return doc


@dataclasses.dataclass(frozen=True)
class SquatterClassification:
    """Outcome of inspecting the doc that owns a colliding slug (#31)."""

    kind: str  # "duplicate" | "reclaimable" | "distinct"
    squatter_id: str
    reason: str  # human-readable explanation, surfaced in detail / logs


def _classify_squatter(
    doc: dict[str, Any],
    *,
    squatter_id: str,
    incoming_source_url: str,
) -> SquatterClassification:
    """Classify a slug-squatting Lithos doc against an incoming write (#31).

    Returns one of three outcomes:

    * ``"duplicate"`` — the squatter already represents the same paper
      as the incoming write (matching ``arxiv-id:<id>`` tag, matching
      ``source_url``, or canonical-URL equivalence).  Lithos's URL/cache
      dedup should have caught this; surfacing it here recovers from
      that miss.
    * ``"reclaimable"`` — the squatter is an empty residue from an
      aborted prior write (no tags AND no source_url AND no body).
      Safe to delete and retry the original write.
    * ``"distinct"`` — the squatter is a real, distinct doc that
      happens to slugify the same.  The caller should fall back to
      the suffix-retry path; if THAT also collides, the entry goes
      to the unresolved-collisions backlog.

    Stable-identity matches (#148) are decided by
    :func:`influx.dedup.same_source_reason` (arxiv-id tag, arxiv id in
    the squatter's ``source_url``, exact or canonical URL equality).

    This function is pure: I/O lives in :meth:`LithosClient._retry_slug_collision`.
    """
    tags = _doc_tags(doc)
    sq_source_url = _doc_source_url(doc)
    body = str(doc.get("content") or "").strip()

    match_reason = same_source_reason(
        doc_tags=tags,
        doc_source_url=sq_source_url,
        incoming_source_url=incoming_source_url,
    )
    if match_reason is not None:
        return SquatterClassification(
            kind="duplicate",
            squatter_id=squatter_id,
            reason=f"squatter {match_reason} — treat as duplicate of the same paper",
        )

    # Reclaim path: empty residue.  Conservative: ALL of the following
    # must hold so we never delete a real note that just shares a slug.
    if not tags and not sq_source_url and not body:
        return SquatterClassification(
            kind="reclaimable",
            squatter_id=squatter_id,
            reason=(
                "squatter has no tags, no source_url, and empty body — "
                "stale residue from an aborted prior write"
            ),
        )

    # Genuinely-distinct paper that happens to slugify the same.
    return SquatterClassification(
        kind="distinct",
        squatter_id=squatter_id,
        reason=(
            f"squatter has its own metadata "
            f"(tags={len(tags)}, source_url={sq_source_url!r}, body_len={len(body)})"
        ),
    )


def _merge_tags(existing_tags: list[str], new_tags: list[str]) -> list[str]:
    """Merge tags using the canonical PRD 04 contract (FR-NOTE-5/6/7/8).

    Delegates to :func:`influx.notes.merge_tags` so that Influx-owned
    tags are fully replaced, ``profile:*`` tags are union-merged with
    the rejection guard, and external tags are preserved verbatim.
    """
    return _canonical_merge_tags(existing_tags=existing_tags, new_tags=new_tags)


logger = logging.getLogger(__name__)


@dataclasses.dataclass(frozen=True)
class AgentIdentity:
    """An agent id Influx writes under, as it registers it with Lithos."""

    id: str
    name: str
    type: str = "ingestion-pipeline"


# Lithos refuses a write by an unregistered id (``agent_not_registered``),
# and ``lithos_edge_upsert`` checks ``provenance_actor`` as the agent, so
# every id Influx writes under is registered on each new connection.
PIPELINE_AGENT = AgentIdentity("influx", "Influx Pipeline")
LCMA_RETRIEVE_AGENT = AgentIdentity(
    "influx-lcma-retrieve", "Influx LCMA related_to edges"
)
TIER3_BUILDS_ON_AGENT = AgentIdentity(
    "influx-tier3-builds-on", "Influx Tier 3 builds_on edges"
)
BUILTIN_AGENTS: tuple[AgentIdentity, ...] = (
    PIPELINE_AGENT,
    LCMA_RETRIEVE_AGENT,
    TIER3_BUILDS_ON_AGENT,
)


def _first_text(result: mcp_types.CallToolResult) -> str:
    return next(
        (c.text for c in result.content if isinstance(c, mcp_types.TextContent)), ""
    )


def _error_envelope(result: mcp_types.CallToolResult) -> str | None:
    """``"code: message"`` when *result* is Lithos's JSON error envelope.

    Lithos refuses many calls (``agent_not_registered``,
    ``invalid_agent_id``, …) with an ordinary result whose body is
    ``{"status": "error", ...}``, not a tool error.
    """
    try:
        body = json.loads(_first_text(result))
    except json.JSONDecodeError:
        return None
    if isinstance(body, dict) and body.get("status") == "error":
        return f"{body.get('code', 'error')}: {body.get('message', '')}"
    return None


def _registration_refusal(result: mcp_types.CallToolResult) -> str | None:
    """Lithos's reason for refusing a ``lithos_agent_register``, else ``None``.

    Only an explicit error counts: a tool error, or the error envelope
    (``invalid_agent_id``, ``agent_id_case_mismatch``).
    """
    if result.isError:
        return _first_text(result) or "tool error"
    return _error_envelope(result)


class LithosClient:
    """Lazy-connecting SSE-backed MCP client for Lithos.

    The SSE connection is established on first tool-call use (not at
    construction) and reused for the duration of the run (FR-MCP-2).

    Only ``LITHOS_MCP_TRANSPORT=sse`` is supported in v1; any other
    value raises ``ConfigError`` before a connection is attempted
    (FR-MCP-1).
    """

    def __init__(
        self,
        *,
        url: str,
        transport: str = "sse",
        extra_agents: Sequence[AgentIdentity] = (),
    ) -> None:
        if transport != "sse":
            raise ConfigError(
                f"Unsupported LITHOS_MCP_TRANSPORT={transport!r}; "
                "only 'sse' is supported in v1"
            )
        if not url:
            raise ConfigError("LITHOS_URL is required but empty")
        self._url = url
        builtin_ids = {a.id for a in BUILTIN_AGENTS}
        self._agents: tuple[AgentIdentity, ...] = (
            *BUILTIN_AGENTS,
            *(a for a in extra_agents if a.id not in builtin_ids),
        )
        self._session: ClientSession | None = None
        self._exit_stack: AsyncExitStack | None = None
        self._connect_lock = asyncio.Lock()

    @property
    def agents(self) -> tuple[AgentIdentity, ...]:
        """The ids this client registers on every (re-)connection."""
        return self._agents

    async def _register_agents(self, session: ClientSession) -> None:
        """Register every id in :attr:`agents` (FR-MCP-8).

        Re-registering is idempotent and fills in a known id's name and
        type.  A refusal (a malformed or case-variant id) is logged, not
        raised: the connection stays usable, and writes under that id fail
        with Lithos's own error.
        """
        for agent in self._agents:
            result = await session.call_tool(
                "lithos_agent_register",
                {"id": agent.id, "name": agent.name, "type": agent.type},
            )
            refusal = _registration_refusal(result)
            if refusal is None:
                logger.info("Registered agent with Lithos (id=%s)", agent.id)
            else:
                logger.warning(
                    "Lithos refused agent registration id=%s: %s", agent.id, refusal
                )

    async def _ensure_connected(self) -> ClientSession:
        """Lazily establish the SSE connection on first use.

        On every new connection (including reconnects after an SSE drop),
        ``lithos_agent_register`` is called for each id in :attr:`agents`
        so Lithos knows every identity Influx writes under (FR-MCP-8,
        AC-05-G).
        """
        if self._session is not None:
            return self._session

        async with self._connect_lock:
            # Double-check after acquiring the lock.
            if self._session is not None:
                return self._session

            stack = AsyncExitStack()
            try:
                read_stream, write_stream = await stack.enter_async_context(
                    sse_client(self._url)
                )
                session = await stack.enter_async_context(
                    ClientSession(
                        read_stream,
                        write_stream,
                        client_info=mcp_types.Implementation(
                            name="influx", version="0.1.0"
                        ),
                    )
                )
                await session.initialize()

                # Register with Lithos on every new connection (FR-MCP-8):
                # a reset Lithos may have lost the ids since the last one.
                await self._register_agents(session)

                self._exit_stack = stack
                self._session = session
                logger.info("Lithos SSE connection established to %s", self._url)
                return session
            except (LithosError, LCMAError, McpError):
                # Already-typed errors propagate unchanged.  An McpError
                # raised during agent-register is normalised to LCMAError
                # downstream by _call_lcma_tool.
                await stack.aclose()
                raise
            except Exception as exc:
                # A transport/connection failure (httpx.ConnectError, OSError,
                # or the anyio TaskGroup's ExceptionGroup wrapping them when
                # Lithos is unreachable) would otherwise leak raw to callers.
                # The fire-and-forget inbox tick catches (LithosError,
                # LCMAError) but not a bare ExceptionGroup, so the exception
                # escaped as an unretrieved task error (#231).  Normalise it
                # to a LithosError so every caller handles "Lithos
                # unreachable" through one typed path.  ``except Exception``
                # (not BaseException) lets CancelledError / KeyboardInterrupt
                # propagate untouched.
                await stack.aclose()
                raise LithosError(
                    "connection_failed",
                    operation="connect",
                    detail=f"could not connect to Lithos at {self._url}: {exc!r}",
                ) from exc

    async def reconnect(self) -> None:
        """Drop the current SSE connection and re-establish it.

        On the new connection ``lithos_agent_register`` is called again
        automatically (AC-05-G reconnect re-register).
        """
        await self.close()
        await self._ensure_connected()

    async def cache_lookup(
        self, *, query: str | None, source_url: str | None
    ) -> mcp_types.CallToolResult:
        """Look up a note in the Lithos cache (FR-MCP-3, AC-05-A).

        Both *query* and *source_url* are required — the chokepoint
        raises ``LithosError("missing_lookup_arg")`` BEFORE any RPC
        when either argument is ``None`` or an empty string.
        """
        if not query:
            raise LithosError(
                "missing_lookup_arg",
                operation="cache_lookup",
                detail="query is required",
            )
        if not source_url:
            raise LithosError(
                "missing_lookup_arg",
                operation="cache_lookup",
                detail="source_url is required",
            )
        return await self.call_tool(
            "lithos_cache_lookup",
            {"query": query, "source_url": source_url},
        )

    def _result_text(
        self,
        result: mcp_types.CallToolResult,
        *,
        operation: str,
    ) -> str:
        """Extract the first text payload from a tool result."""
        try:
            text = result.content[0].text  # type: ignore[union-attr]
        except (AttributeError, IndexError) as exc:
            raise LithosError(
                "malformed_tool_response",
                operation=operation,
                detail="missing text content",
            ) from exc
        if not isinstance(text, str):
            raise LithosError(
                "malformed_tool_response",
                operation=operation,
                detail="non-string text content",
            )
        return text

    def _result_json_dict(
        self,
        result: mcp_types.CallToolResult,
        *,
        operation: str,
    ) -> dict[str, Any]:
        """Decode a tool result into a JSON object with consistent errors."""
        text = self._result_text(result, operation=operation)
        if getattr(result, "isError", False) is True:
            raise LithosError(
                f"{operation} failed",
                operation=operation,
                detail=text,
            )
        try:
            body = json.loads(text)
        except json.JSONDecodeError as exc:
            raise LithosError(
                "malformed_tool_response",
                operation=operation,
                detail="invalid JSON payload",
            ) from exc
        if not isinstance(body, dict):
            raise LithosError(
                "malformed_tool_response",
                operation=operation,
                detail="JSON payload was not an object",
            )
        return body

    async def cache_lookup_body(
        self, *, query: str | None, source_url: str | None
    ) -> dict[str, Any]:
        """Run ``cache_lookup``, decode the JSON body, and verify the hit.

        Every decoded lookup goes through here.  ``hit`` in the returned
        body means Lithos found a note stored under *source_url* in its
        URL index (``match: "source_url"``;
        :func:`influx.dedup.verify_cache_hit`).  Any other hit comes back
        as a miss carrying ``ignored_neighbour`` and is logged as a
        warning: it means a Lithos older than lithos-core d0392561, whose
        semantic fallback reported unrelated notes as hits (Lithos task
        e4300784).
        """
        body = self._result_json_dict(
            await self.cache_lookup(query=query, source_url=source_url),
            operation="cache_lookup",
        )
        verified = verify_cache_hit(body)
        if body.get("hit") and not verified.get("hit"):
            neighbour = verified["ignored_neighbour"]
            logger.warning(
                "cache_lookup hit ignored: not a source_url match "
                "requested_source_url=%s match=%s neighbour_id=%s "
                "neighbour_source_url=%s neighbour_title=%r "
                "reason=not_source_url_match",
                source_url,
                neighbour["match"],
                neighbour["id"],
                neighbour["source_url"],
                neighbour["title"],
            )
        return verified

    async def cache_lookup_for_item(
        self,
        *,
        title: str,
        source_url: str | None,
        abstract_or_summary: str | None = None,
    ) -> mcp_types.CallToolResult:
        """Compose dedup query + cache lookup for an arXiv/RSS item.

        Single source-agnostic chokepoint that ensures the
        ``title + first_sentence(abstract_or_summary)`` rule from
        FR-MCP-3 / AC-05-B is always applied identically across arXiv
        and RSS callers.  Raises ``LithosError("missing_lookup_arg")``
        before any RPC when *title* or *source_url* is missing.
        """
        return await self.cache_lookup(
            query=_item_dedup_query(title, abstract_or_summary),
            source_url=source_url,
        )

    async def cache_lookup_by_url_body(
        self,
        *,
        source_url: str,
    ) -> dict[str, Any]:
        """Source-URL-only cache lookup (issue #128).

        Sends ``query=source_url`` so the Lithos server matches on
        the exact URL.  Used as a defensive fallback after the primary
        title-based dedup query misses, and as the canonical chokepoint
        for any caller that needs to ask "do you have a note for this
        exact source_url?" (e.g. ``content_too_large`` recovery).

        Raises ``LithosError("missing_lookup_arg")`` before any RPC
        when *source_url* is empty.
        """
        if not source_url:
            raise LithosError(
                "missing_lookup_arg",
                operation="cache_lookup",
                detail="source_url is required",
            )
        return await self.cache_lookup_body(query=source_url, source_url=source_url)

    async def cache_lookup_for_item_body(
        self,
        *,
        title: str,
        source_url: str | None,
        abstract_or_summary: str | None = None,
    ) -> dict[str, Any]:
        """Item-identity lookup through the verified :meth:`cache_lookup_body`."""
        return await self.cache_lookup_body(
            query=_item_dedup_query(title, abstract_or_summary),
            source_url=source_url,
        )

    async def read_note(self, *, note_id: str) -> dict[str, Any]:
        """Read a note by ID (used for version_conflict re-reads).

        The returned dict is envelope-normalised (#187): structured
        fields Lithos nests under ``metadata`` are hoisted to the top
        level so downstream top-level ``note.get(...)`` reads — notably
        the repair sweep's rewrite-arg construction — see the correct
        values instead of empties.
        """
        # SINGLE NORMALISATION CHOKEPOINT for the lithos_read tool (#187/#190).
        # This is the only place the raw "lithos_read" tool may be invoked: it
        # is the one call site that runs _normalise_read_envelope, which hoists
        # the metadata-nested fields Lithos returns. Reading the tool anywhere
        # else bypasses normalisation and reintroduces #187 (notes stripped into
        # influx:source-invalid zombies). Always read via read_note(); never
        # invoke the lithos_read tool directly elsewhere. Enforced by
        # tests/unit/test_lithos_read_chokepoint.py.
        result = await self.call_tool("lithos_read", {"id": note_id})
        return _normalise_read_envelope(
            self._result_json_dict(result, operation="read_note")
        )

    async def write_note(
        self,
        *,
        title: str,
        content: str,
        agent: str = "influx",
        path: str,
        source_url: str,
        tags: list[str],
        confidence: float,
        note_type: str = "summary",
        namespace: str = "influx",
        expires_at: str | None = None,
    ) -> WriteResult:
        """Write a note to Lithos with envelope handling (FR-MCP-6/7).

        Handles ``duplicate`` (merge into the existing note Lithos names,
        FR-NOTE-6 — see :meth:`_merge_on_duplicate`),
        ``invalid_input`` (logged + skipped, no exception),
        ``slug_collision`` (retry once with disambiguating title suffix,
        AC-05-D), and ``content_too_large`` (trim + retry, §9.7).
        Returns a :class:`WriteResult` so callers can inspect the
        outcome and increment counters (e.g. ``dedup_skipped``).

        Strict-mode contract (#178): ``content`` must be body-only
        markdown — no leading ``---``-fenced YAML frontmatter block.
        Lithos owns the outer frontmatter and persists ``tags`` /
        ``source_url`` / ``confidence`` / ``note_type`` / ``namespace``
        from the API parameters on this call (spec §5.1).  A
        ``LithosError`` is raised if ``content`` starts with ``---\\n``
        so a renderer regression that re-introduces the embedded
        frontmatter shape fails loudly at the boundary instead of
        silently doubling the on-disk state.

        Canonical-URL normalization (FR-MCP-4): ``source_url`` is
        normalised via :func:`influx.urls.normalise_url` before being
        forwarded to ``lithos_write``.  Pre-#178 this happened inside
        the rendered frontmatter; after the renderer change, the
        ``write_note`` boundary owns it so callers don't have to
        pre-normalise.  Lithos's internal ``normalize_url`` would
        canonicalise for dedup-map storage anyway, but normalising
        here keeps Influx's own logs / telemetry / ``WriteResult``
        in canonical form and stops dedupe identity from drifting
        for any caller that passes a tracking-param-laden URL.
        """
        if content.startswith("---\n") or content.startswith("---\r\n"):
            raise LithosError(
                "content begins with a '---' frontmatter fence — "
                "the lithos_write contract requires body-only content; "
                "tags / source_url / confidence / note_type / namespace "
                "must be passed as API parameters, not inlined in content "
                "(spec §5.1, issue #178)",
                operation="write_note",
                detail="embedded_frontmatter",
            )
        # FR-MCP-4: canonicalise source_url at the API boundary.  See
        # ``safe_normalise_url`` — never crash the write loop on a
        # malformed URL, fall through with the raw value so the write
        # at least attempts (Lithos will reject it as invalid_input
        # if it really is unusable).
        canonical_source_url = safe_normalise_url(source_url)
        args: dict[str, Any] = {
            "title": title,
            "content": content,
            "agent": agent,
            "path": path,
            "source_url": canonical_source_url,
            "tags": list(tags),
            "confidence": confidence,
            "note_type": note_type,
            "namespace": namespace,
        }
        if expires_at is not None:
            args["expires_at"] = expires_at
        result = await self.call_tool("lithos_write", args)
        parsed = self._parse_write_response(result, source_url=canonical_source_url)

        if parsed.status == "slug_collision":
            recovered = await self._retry_slug_collision(
                args, source_url=canonical_source_url, initial_collision=parsed
            )
            if recovered.status == "duplicate":
                # Recovery that names the note stored under this source_url
                # merges like a plain duplicate; one without an id stays put.
                return await self._merge_on_duplicate(args, duplicate=recovered)
            return recovered

        if parsed.status == "content_too_large":
            return await self._retry_content_too_large(
                args,
                source_url=canonical_source_url,
                original_tags=tags,
            )

        if parsed.status == "duplicate":
            return await self._merge_on_duplicate(args, duplicate=parsed)

        return parsed

    # ── Slug-collision retry (AC-05-D) ──────────────────────────────

    async def _retry_slug_collision(
        self,
        args: dict[str, Any],
        *,
        source_url: str,
        initial_collision: WriteResult,
    ) -> WriteResult:
        """Recover from slug_collision by stable-identity then squatter shape.

        Strategy (issue #148 builds on the #31 squatter-shape dispatch):

        0. **Stable-identity pre-check** (#148): before any squatter
           inspection, run a source-URL-keyed ``lithos_cache_lookup``.
           A hit means Lithos already has a note for this exact source
           URL — slug collision was incidental and the right answer is
           ``duplicate``.  This converts the "Lithos found the conflict
           only at write time" noise into a clean dedupe outcome and
           keeps the ingestion path idempotent for repeated runs.
        1. Read the squatter via the ``existing_id`` lithos returned in
           the initial collision envelope.
        2. Classify (:func:`_classify_squatter`):

           * ``duplicate`` — squatter shares the incoming write's
             ``arxiv-id``, ``source_url``, or canonical URL.  Return as
             ``duplicate``.
           * ``reclaimable`` — squatter is empty residue (no tags, no
             source_url, no body).  Delete it then re-issue the original
             write.
           * ``distinct`` — squatter is a real, different doc that
             happens to slugify the same.  Try the AC-05-D suffix once.
             If THAT also collides, recurse the inspection (in case the
             suffixed slug is itself residue) — once.

        Anything still ``slug_collision`` after the recovery chain is
        returned to the caller, which (in the scheduler) appends to the
        unresolved-collisions backlog file.
        """
        from influx import metrics

        first_title = args["title"]

        # Round 0 (#148): stable-identity pre-check.  If Lithos already
        # has a note for this source URL, the slug collision is just
        # noise around an existing duplicate — fold it into the dedup
        # outcome rather than fighting through suffix retries.
        url_recovery = await self._url_identity_recovery(
            source_url=source_url, metrics_module=metrics
        )
        if url_recovery is not None:
            return url_recovery

        # Round 1: inspect the squatter named in the initial collision.
        recovered = await self._try_recover_collision(
            args,
            source_url=source_url,
            collision=initial_collision,
            metrics_module=metrics,
        )

        if recovered.status != "slug_collision":
            return recovered

        # Round 2: the suffix retry collided too.  One more inspection in
        # case the suffixed-slug squatter is itself a reclaimable residue.
        suffix = _extract_slug_suffix(source_url)
        retry_title = first_title + suffix
        suffixed_args = {**args, "title": retry_title}
        recovered = await self._try_recover_collision(
            suffixed_args,
            source_url=source_url,
            collision=recovered,
            metrics_module=metrics,
            allow_suffix_retry=False,
        )

        if recovered.status == "slug_collision":
            # Issue #32: surface BOTH colliding squatters in the final
            # detail so the operator-facing WARNING / unresolved-collision
            # backlog enumerates the first AND the retry squatter — not
            # just the retry's id.  An operator can then clean both with
            # one command.  The per-attempt envelope details are otherwise
            # lost because each retry overwrites the previous WriteResult.
            recovered = dataclasses.replace(
                recovered,
                detail=_format_unresolved_detail(
                    first_existing_id=_existing_id_from_detail(
                        initial_collision.detail
                    ),
                    first_slug=first_title,
                    retry_existing_id=_existing_id_from_detail(recovered.detail),
                    retry_slug=retry_title,
                    retry_detail=recovered.detail,
                ),
            )
            logger.warning(
                "lithos_write slug_collision unresolved after recovery for %s: %s",
                source_url,
                recovered.detail,
            )
        return recovered

    async def _url_identity_recovery(
        self,
        *,
        source_url: str,
        metrics_module: Any,
    ) -> WriteResult | None:
        """Stable-identity pre-check for slug_collision recovery (#148).

        Issues a ``source_url``-keyed ``lithos_cache_lookup``.  When the
        lookup hits, Lithos already has a note for this exact URL — the
        slug collision is incidental, the correct outcome is
        ``duplicate``.  Returns ``None`` when the lookup misses (caller
        falls through to the existing squatter-shape dispatch) or when
        *source_url* is empty.

        Lookup failures (network, malformed response) return ``None`` so
        the recovery chain still runs — this pre-check is purely a
        latency/noise optimisation, never a correctness gate.
        """
        if not source_url:
            return None
        try:
            body = await self.cache_lookup_by_url_body(source_url=source_url)
        except (LithosError, McpError):
            # Defensive: never crash the write loop because the
            # pre-check failed.  Fall through to squatter inspection.
            logger.warning(
                "slug_collision url-identity pre-check failed for %s; "
                "falling back to squatter inspection",
                source_url,
                exc_info=True,
            )
            return None
        except Exception:  # noqa: BLE001 — see comment above
            logger.warning(
                "slug_collision url-identity pre-check raised unexpectedly "
                "for %s; falling back to squatter inspection",
                source_url,
                exc_info=True,
            )
            return None

        doc = cache_hit_document(body)
        if doc is None:
            return None

        raw_id = doc.get("id")
        existing_id = raw_id if isinstance(raw_id, str) else ""

        metrics_module.slug_collision_url_recovery().add(1)
        logger.info(
            "slug_collision recovered via source_url identity for %s "
            "(existing_id=%s) — Lithos already had this URL",
            source_url,
            existing_id or "<unknown>",
        )
        return WriteResult(
            status="duplicate",
            source_url=source_url,
            detail=(
                f"recovered: source_url already in lithos "
                f"(existing_id={existing_id or '<unknown>'})"
            ),
            note_id=existing_id,
        )

    async def _try_recover_collision(
        self,
        args: dict[str, Any],
        *,
        source_url: str,
        collision: WriteResult,
        metrics_module: Any,
        allow_suffix_retry: bool = True,
    ) -> WriteResult:
        """Single recovery round.  Returns the ``WriteResult`` to surface.

        When ``allow_suffix_retry=True`` (round 1) and the squatter is
        ``distinct``, this method issues the AC-05-D suffix retry and
        returns its result (which may itself be a ``slug_collision``
        for the outer to handle in round 2).
        """
        squatter_id = _existing_id_from_detail(collision.detail)
        if not squatter_id:
            # No squatter id to inspect (e.g. older lithos response shape).
            # Fall through to the conservative AC-05-D suffix retry.
            if allow_suffix_retry:
                return await self._suffix_retry(args, source_url=source_url)
            return collision

        try:
            doc = await self.read_note(note_id=squatter_id)
        except Exception:  # noqa: BLE001 — read failure shouldn't crash the write loop
            logger.warning(
                "slug_collision squatter inspection failed for %s id=%s; "
                "falling back to suffix retry",
                source_url,
                squatter_id,
            )
            if allow_suffix_retry:
                return await self._suffix_retry(args, source_url=source_url)
            return collision

        classification = _classify_squatter(
            doc, squatter_id=squatter_id, incoming_source_url=source_url
        )

        if classification.kind == "duplicate":
            metrics_module.slug_collision_dedup_recovery().add(1)
            logger.info(
                "slug_collision recovered as duplicate for %s: %s",
                source_url,
                classification.reason,
            )
            # The squatter is this item's note; name it so the
            # multi-profile merge can update it.
            return WriteResult(
                status="duplicate",
                source_url=source_url,
                detail=f"recovered: {classification.reason}",
                note_id=squatter_id,
            )

        if classification.kind == "reclaimable":
            metrics_module.slug_collision_reclaimed().add(1)
            logger.warning(
                "slug_collision reclaimed empty squatter for %s id=%s: %s",
                source_url,
                squatter_id,
                classification.reason,
            )
            await self.call_tool(
                "lithos_delete", {"id": squatter_id, "agent": "influx"}
            )
            # Re-issue the original write — the slug is now free.
            result = await self.call_tool("lithos_write", args)
            return self._parse_write_response(result, source_url=source_url)

        # 'distinct' — fall back to the AC-05-D suffix retry.
        if not allow_suffix_retry:
            return collision
        return await self._suffix_retry(args, source_url=source_url)

    async def _suffix_retry(
        self, args: dict[str, Any], *, source_url: str
    ) -> WriteResult:
        """Single AC-05-D suffix retry for the genuinely-distinct case."""
        suffix = _extract_slug_suffix(source_url)
        retry_args = {**args, "title": args["title"] + suffix}
        result = await self.call_tool("lithos_write", retry_args)
        return self._parse_write_response(result, source_url=source_url)

    # ── Multi-profile merge on duplicate (FR-NOTE-6) ────────────────

    async def _merge_on_duplicate(
        self, args: dict[str, Any], *, duplicate: WriteResult
    ) -> WriteResult:
        """Merge this create-path write into the note Lithos already holds.

        Lithos answers a create for a ``source_url`` it already indexes with
        ``duplicate`` + ``duplicate_of.id`` (lithos task c1196e30).  Read
        that note, merge with :func:`influx.note_merge.merge_into_existing`,
        and update it by ``id`` + ``expected_version``.  A ``version_conflict``
        means another writer got there first: re-read and merge once more,
        then give up (logged).

        Returns *duplicate* unchanged when there is no note to merge into,
        it can't be read, it isn't Influx-authored, or the merge adds
        nothing (the Profile is already on the note).
        """
        existing_id = duplicate.note_id
        if not existing_id:
            return duplicate
        outcome = duplicate
        for _attempt in range(2):
            try:
                existing = await self.read_note(note_id=existing_id)
            except (LithosError, McpError):
                logger.warning(
                    "multi-profile merge skipped for %s: could not read "
                    "existing note %s",
                    duplicate.source_url,
                    existing_id,
                    exc_info=True,
                )
                return duplicate
            outcome = await self._write_merge(
                args, existing=existing, duplicate=duplicate
            )
            if outcome.status != "version_conflict":
                return outcome
        logger.warning(
            "lithos_write version_conflict retry failed for %s (merging into note %s)",
            duplicate.source_url,
            existing_id,
        )
        return dataclasses.replace(outcome, note_id=existing_id)

    async def _write_merge(
        self,
        args: dict[str, Any],
        *,
        existing: dict[str, Any],
        duplicate: WriteResult,
    ) -> WriteResult:
        """Merge *args* into *existing* and send one update (plus fallback)."""
        existing_tags = _doc_tags(existing)
        if _INFLUX_AUTHOR_TAG not in existing_tags:
            logger.info(
                "multi-profile merge skipped for %s: note %s is not Influx-authored",
                duplicate.source_url,
                duplicate.note_id,
            )
            return _merge_skipped(duplicate, "existing note not Influx-authored")
        version = existing.get("version")
        if not isinstance(version, int) or isinstance(version, bool):
            # Without expected_version the update would be a blind overwrite
            # of whatever a concurrent writer (or a user) just saved.
            logger.warning(
                "multi-profile merge skipped for %s: note %s read with no version",
                duplicate.source_url,
                duplicate.note_id,
            )
            return _merge_skipped(duplicate, "existing note has no version")
        title = _first_non_empty_str(existing, ("title",)) or str(args["title"])

        def update_base(merged: MergedNote) -> dict[str, Any]:
            # ``path`` / ``source_url`` / ``note_type`` / ``namespace`` are
            # left out so Lithos keeps the note's own; the existing title
            # keeps the slug (and file) where it is.
            return {
                "id": duplicate.note_id,
                "agent": args["agent"],
                "title": title,
                "content": merged.content,
                "tags": merged.tags,
                "confidence": merged.confidence,
                "expected_version": version,
            }

        def merge(*, keep_existing_body: bool) -> MergedNote | None:
            return merge_into_existing(
                title=title,
                existing_content=str(existing.get("content") or ""),
                existing_tags=existing_tags,
                existing_confidence=_doc_confidence(existing),
                incoming_content=str(args["content"]),
                incoming_tags=list(args["tags"]),
                incoming_confidence=float(args["confidence"]),
                keep_existing_body=keep_existing_body,
            )

        merged = merge(keep_existing_body=False)
        if merged is None:
            return _merge_skipped(duplicate, "nothing to merge")
        parsed = await self._send_merge(update_base(merged), merged, duplicate)
        if parsed.status == "content_too_large" and not merged.kept_existing_body:
            # The richer incoming body doesn't fit; the existing one did.
            merged = merge(keep_existing_body=True)
            if merged is None:
                return _merge_skipped(duplicate, "nothing to merge")
            parsed = await self._send_merge(update_base(merged), merged, duplicate)
        if parsed.status == "content_too_large":
            logger.warning(
                "lithos_write content_too_large merging into note %s for %s "
                "— leaving the note untouched",
                duplicate.note_id,
                duplicate.source_url,
            )
            return dataclasses.replace(
                duplicate, status="content_too_large_skipped", detail="merge"
            )
        return parsed

    async def _send_merge(
        self, update: dict[str, Any], merged: MergedNote, duplicate: WriteResult
    ) -> WriteResult:
        """Send the merge *update* to Lithos and log a successful merge."""
        result = await self.call_tool("lithos_write", update)
        parsed = self._parse_write_response(result, source_url=duplicate.source_url)
        if parsed.status in ("created", "updated"):
            logger.info(
                "multi-profile merge into note %s for %s: added_profiles=%s body=%s",
                duplicate.note_id,
                duplicate.source_url,
                ",".join(merged.added_profiles) or "none",
                "existing" if merged.kept_existing_body else "incoming",
            )
        return parsed

    # ── Content-too-large retry (§9.7) ──────────────────────────────

    async def _check_existing_note(self, source_url: str) -> dict[str, Any] | None:
        """Check whether an Influx-authored note exists for *source_url*.

        Thin wrapper over :meth:`cache_lookup_by_url_body`: returns the
        hit's ``document`` (so the repair path merges its real ``tags``),
        ``None`` on a miss.  The detection mechanism is a cache lookup by
        ``source_url`` — implementation-defined per AC of US-010.
        """
        body = await self.cache_lookup_by_url_body(source_url=source_url)
        return cache_hit_document(body)

    async def _retry_content_too_large(
        self,
        args: dict[str, Any],
        *,
        source_url: str,
        original_tags: list[str],
    ) -> WriteResult:
        """Handle ``content_too_large`` per master PRD §9.7.

        Step 1: drop Tier 2 (``## Full Text``), keep Tier 1 + Tier 3,
        retry once.

        Step 2 (on second ``content_too_large``):
        - **Create path** (no existing note): skip + log + count.
        - **Repair path** (existing note): handled by US-011.
        """
        # Step 1: drop Tier 2 and retry.
        trimmed = drop_tier2(args["content"])
        retry_args = {**args, "content": trimmed}
        result = await self.call_tool("lithos_write", retry_args)
        parsed = self._parse_write_response(result, source_url=source_url)
        if parsed.status == "duplicate":
            # Lithos checks size before its source_url index, so a known
            # URL only reports ``duplicate`` once the content fits.
            return await self._merge_on_duplicate(retry_args, duplicate=parsed)
        if parsed.status != "content_too_large":
            return parsed

        # Step 2: second content_too_large — branch on create vs repair.
        existing = await self._check_existing_note(source_url)
        if existing is None:
            # Create path: skip, no degraded placeholder (AC-05-F).
            logger.warning(
                "lithos_write content_too_large (create path) for %s — skipping item",
                source_url,
            )
            return WriteResult(
                status="content_too_large_skipped",
                source_url=source_url,
                detail="create_path",
            )

        # Repair path: Tier-1-only retry (US-011).
        return await self._retry_content_too_large_repair(
            args,
            source_url=source_url,
            existing=existing,
            original_tags=original_tags,
        )

    async def _retry_content_too_large_repair(
        self,
        args: dict[str, Any],
        *,
        source_url: str,
        existing: dict[str, Any],
        original_tags: list[str],
    ) -> WriteResult:
        """Repair-path Tier-1-only retry (US-011, master PRD §9.7).

        Drops Tier 2 AND Tier 3, tags ``influx:repair-needed``, retries
        once.  If that also fails: leave existing note untouched, count +
        log, no abort, no ``updated_at`` advance.
        """
        tier1_content = drop_tier2_and_tier3(args["content"])
        existing_tags: list[str] = existing.get("tags", [])
        merged_tags = _merge_tags(
            existing_tags, [*original_tags, "influx:repair-needed"]
        )
        repair_args = {
            **args,
            "content": tier1_content,
            "tags": merged_tags,
        }
        result = await self.call_tool("lithos_write", repair_args)
        parsed = self._parse_write_response(result, source_url=source_url)
        if parsed.status == "duplicate":
            return await self._merge_on_duplicate(repair_args, duplicate=parsed)
        if parsed.status == "content_too_large":
            # Tier 1 alone too large — leave existing note untouched.
            logger.warning(
                "lithos_write content_too_large (repair path, "
                "Tier-1-only) for %s — leaving existing note "
                "untouched",
                source_url,
            )
            return WriteResult(
                status="content_too_large_skipped",
                source_url=source_url,
                detail="repair_path_tier1_failed",
            )
        return parsed

    # ── Response parsing ────────────────────────────────────────────

    def _parse_write_response(
        self,
        result: mcp_types.CallToolResult,
        *,
        source_url: str,
    ) -> WriteResult:
        """Parse a ``lithos_write`` response and handle envelopes."""
        text = result.content[0].text  # type: ignore[union-attr]
        body = json.loads(text)
        status = write_status(body)

        if status == "duplicate":
            # ``duplicate_of`` names the note already stored under this
            # source_url; the multi-profile merge updates it (c1196e30).
            dup = body.get("duplicate_of")
            existing_id = (
                _first_non_empty_str(dup, ("id",)) if isinstance(dup, Mapping) else ""
            )
            return WriteResult(
                status="duplicate", source_url=source_url, note_id=existing_id
            )

        if status == "invalid_input":
            reason = _first_non_empty_str(body, ("message", "reason")) or "unknown"
            logger.warning(
                "lithos_write invalid_input for %s: %s",
                source_url,
                reason,
            )
            return WriteResult(
                status="invalid_input",
                source_url=source_url,
                detail=reason,
            )

        if status == "slug_collision":
            # Lithos's slug_collision envelope carries ``existing_id`` and
            # ``message`` (lithos/server.py); preserve them as ``detail`` so
            # the operator-facing WARNING in scheduler.py can name the
            # squatting note rather than logging an empty string.  See the
            # 2026-05-02 staging incident: the only signal of the colliding
            # doc was thrown away here.
            existing_id = body.get("existing_id", "")
            message = body.get("message", "")
            if existing_id and message:
                detail = f"existing_id={existing_id}; {message}"
            elif existing_id:
                detail = f"existing_id={existing_id}"
            else:
                detail = message
            return WriteResult(
                status="slug_collision",
                source_url=source_url,
                detail=detail,
            )

        if status == "version_conflict":
            # Only an update with a stale ``expected_version`` gets this (the
            # multi-profile merge); Lithos sends ``current_version``, no id.
            return WriteResult(
                status="version_conflict",
                source_url=source_url,
                detail=_first_non_empty_str(body, ("message",)),
            )

        if status == "content_too_large":
            return WriteResult(
                status="content_too_large",
                source_url=source_url,
            )

        if status in ("created", "updated"):
            # Success — the note's ``id`` is plumbed through so LCMA can use
            # it as the ``source_note_id`` on subsequent ``edge_upsert`` calls.
            return WriteResult(
                status=status,
                source_url=source_url,
                note_id=_first_non_empty_str(body, ("id",)),
            )

        # Undocumented / unexpected envelope (e.g. ``status="error"``).
        # Surface whatever diagnostic the server returned so the failure
        # is root-causable from logs alone — see staging incident
        # 2026-04-30 where a bare ``status=error`` left no breadcrumb.
        detail = _first_non_empty_str(body, ("reason", "detail", "error", "message"))
        body_excerpt = "" if detail else json.dumps(body, default=str)[:500]
        logger.warning(
            "lithos_write returned non-success status=%s for %s: %s",
            status or "<empty>",
            source_url,
            detail or body_excerpt,
            extra={
                "lithos_status": status,
                "source_url": source_url,
                "detail": detail,
                "body_excerpt": body_excerpt,
            },
        )
        return WriteResult(
            status=status,
            source_url=source_url,
            detail=detail,
        )

    async def list_notes(
        self,
        *,
        tags: list[str],
        limit: int | None = None,
        order_by: str | None = None,
        order: str | None = None,
    ) -> mcp_types.CallToolResult:
        """List notes by tag filter (FR-MCP-5, FR-REP-1).

        Invokes the underlying MCP ``lithos_list`` tool with the provided
        *tags* and optional *limit*.  ``order_by`` and ``order`` are accepted
        for compatibility with callers, but current Lithos does not expose
        server-side ordering on ``lithos_list``; callers that need ordering
        should sort the returned items locally.  The server response is
        returned unchanged so callers can inspect titles/IDs directly.

        Parameters
        ----------
        order_by:
            Field to sort by (e.g. ``"updated_at"``).  Accepted for API
            compatibility but not forwarded to Lithos.
        order:
            Sort direction (``"asc"`` or ``"desc"``).  Accepted for API
            compatibility but not forwarded to Lithos.
        """
        del order_by, order
        args: dict[str, Any] = {"tags": tags}
        if limit is not None:
            args["limit"] = limit
        return await self.call_tool("lithos_list", args)

    async def list_notes_body(
        self,
        *,
        tags: list[str],
        limit: int | None = None,
        order_by: str | None = None,
        order: str | None = None,
    ) -> dict[str, Any]:
        """Run ``list_notes`` and decode the JSON body."""
        return self._result_json_dict(
            await self.list_notes(
                tags=tags,
                limit=limit,
                order_by=order_by,
                order=order,
            ),
            operation="list_notes",
        )

    async def list_archive_terminal_arxiv_ids(
        self,
        *,
        profile: str,
    ) -> frozenset[str]:
        """Return the arxiv-ids of notes tagged ``influx:archive-terminal``
        for *profile* (issue #14).

        Used by the inspector to short-circuit ``download_archive`` for
        papers whose archive is known to be permanently unfetchable
        (e.g. >100 MB PDFs that already accumulated the cap of counted
        download failures during the repair sweep).  Returns an empty
        frozenset when Lithos is unreachable or returns no items so the
        run continues at worst as today.
        """
        try:
            body = await self.list_notes_body(
                tags=["influx:archive-terminal", f"profile:{profile}"],
            )
        except (LithosError, McpError):
            logger.warning(
                "list_archive_terminal_arxiv_ids: lithos_list failed for "
                "profile %r; assuming empty terminal set",
                profile,
                exc_info=True,
            )
            return frozenset()

        items = body.get("items") if isinstance(body, dict) else None
        if not isinstance(items, list):
            return frozenset()

        ids: set[str] = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            tags = item.get("tags")
            if not isinstance(tags, list):
                continue
            for tag in tags:
                if isinstance(tag, str) and tag.startswith("arxiv-id:"):
                    ids.add(tag[len("arxiv-id:") :])
                    break
        return frozenset(ids)

    # ── LCMA wrappers (PRD 08) ──────────────────────────────────────

    async def _call_lcma_tool(
        self, name: str, arguments: dict[str, Any]
    ) -> mcp_types.CallToolResult:
        """Call an LCMA tool, translating unknown-tool failures.

        Translates *only* genuine unsupported-tool failures into
        ``LCMAError("unknown_tool", stage=name)`` (FR-LCMA-6).  Other
        MCP failures — invalid params, internal tool exceptions, output
        validation errors — are surfaced as
        ``LCMAError("call_failed", stage=name, detail=…)`` so callers
        can distinguish deployment misconfiguration from ordinary
        per-call failures and so the US-007 abort/degraded-readiness
        path is reserved for the former.

        Both error variants carry ``stage=name`` so operators can see
        which LCMA tool failed.
        """
        try:
            result = await self.call_tool(name, arguments)
        except McpError as exc:
            err = getattr(exc, "error", None)
            code = getattr(err, "code", None)
            message = getattr(err, "message", None) or str(exc)
            if code == mcp_types.METHOD_NOT_FOUND or _is_unknown_tool_message(message):
                raise LCMAError("unknown_tool", stage=name, detail=message) from exc
            raise LCMAError("call_failed", stage=name, detail=message) from exc

        if result.isError:
            text = ""
            try:
                text = result.content[0].text  # type: ignore[union-attr]
            except (IndexError, AttributeError):
                text = ""
            if _is_unknown_tool_message(text):
                raise LCMAError("unknown_tool", stage=name, detail=text)
            raise LCMAError("call_failed", stage=name, detail=text)
        return result

    async def retrieve(
        self,
        *,
        query: str,
        limit: int,
        agent_id: str,
        task_id: str,
        tags: list[str],
    ) -> mcp_types.CallToolResult:
        """Call ``lithos_retrieve`` (FR-LCMA-2)."""
        return await self._call_lcma_tool(
            "lithos_retrieve",
            {
                "query": query,
                "limit": limit,
                "agent_id": agent_id,
                "task_id": task_id,
                "tags": tags,
            },
        )

    async def retrieve_body(
        self,
        *,
        query: str,
        limit: int,
        agent_id: str,
        task_id: str,
        tags: list[str],
    ) -> dict[str, Any]:
        """Run ``retrieve`` and decode the JSON body."""
        return self._result_json_dict(
            await self.retrieve(
                query=query,
                limit=limit,
                agent_id=agent_id,
                task_id=task_id,
                tags=tags,
            ),
            operation="retrieve",
        )

    async def edge_upsert(
        self,
        *,
        from_id: str,
        to_id: str,
        type: str,
        weight: float,
        namespace: str = "influx",
        provenance_actor: str | None = None,
        provenance_type: str | None = None,
        evidence: dict[str, Any] | list[Any] | None = None,
        conflict_state: str | None = None,
    ) -> mcp_types.CallToolResult:
        """Call ``lithos_edge_upsert`` (FR-LCMA-3).

        Raises ``LithosError("missing_edge_endpoint")`` before any RPC
        when *from_id* or *to_id* is empty: Lithos would store an edge
        with no source or target (lithos task 9fb58e10).  Raises
        ``LCMAError("call_failed")`` when Lithos refuses the edge with its
        error envelope (e.g. an unregistered ``provenance_actor``), so a
        refused edge is never logged as stored.
        """
        if not from_id or not to_id:
            raise LithosError(
                "missing_edge_endpoint",
                operation="lithos_edge_upsert",
                detail=f"from_id={from_id!r} to_id={to_id!r} type={type}",
            )
        args: dict[str, Any] = {
            "from_id": from_id,
            "to_id": to_id,
            "type": type,
            "weight": weight,
            "namespace": namespace,
        }
        if provenance_actor is not None:
            args["provenance_actor"] = provenance_actor
        if provenance_type is not None:
            args["provenance_type"] = provenance_type
        if evidence is not None:
            args["evidence"] = evidence
        if conflict_state is not None:
            args["conflict_state"] = conflict_state
        result = await self._call_lcma_tool("lithos_edge_upsert", args)
        refusal = _error_envelope(result)
        if refusal is not None:
            raise LCMAError("call_failed", stage="lithos_edge_upsert", detail=refusal)
        return result

    async def task_create(
        self,
        *,
        title: str,
        agent: str,
        tags: list[str],
        description: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> mcp_types.CallToolResult:
        """Call ``lithos_task_create`` (FR-LCMA-5).

        ``description`` + ``metadata`` (inbox submission, ``docs/plans/inbox.md``
        §3) are omitted from the RPC when ``None`` so existing per-Run task
        callers are unaffected.
        """
        args: dict[str, Any] = {"title": title, "agent": agent, "tags": tags}
        if description is not None:
            args["description"] = description
        if metadata is not None:
            args["metadata"] = metadata
        return await self._call_lcma_tool("lithos_task_create", args)

    async def task_create_body(
        self,
        *,
        title: str,
        agent: str,
        tags: list[str],
        description: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Run ``task_create`` and decode the JSON body."""
        return self._result_json_dict(
            await self.task_create(
                title=title,
                agent=agent,
                tags=tags,
                description=description,
                metadata=metadata,
            ),
            operation="task_create",
        )

    async def task_complete(
        self,
        *,
        task_id: str,
        agent: str,
        outcome: str | None = None,
    ) -> mcp_types.CallToolResult:
        """Call ``lithos_task_complete`` (FR-LCMA-5).

        Sends no ``cited_nodes``: Lithos applies them only against a
        ``lithos_retrieve`` receipt for the same task and agent. An inbox
        task never has one, because retrieval runs under each profile's Run
        task (``docs/plans/inbox.md`` §7.2). Run tasks do hold a receipt,
        but Run completion sends no retrieval feedback either.
        """
        args: dict[str, Any] = {"task_id": task_id, "agent": agent}
        if outcome is not None:
            args["outcome"] = outcome
        return await self._call_lcma_tool("lithos_task_complete", args)

    async def task_complete_body(
        self,
        *,
        task_id: str,
        agent: str,
        outcome: str | None = None,
    ) -> dict[str, Any]:
        """Run ``task_complete`` and decode the JSON body."""
        return self._result_json_dict(
            await self.task_complete(
                task_id=task_id,
                agent=agent,
                outcome=outcome,
            ),
            operation="task_complete",
        )

    async def task_list(
        self,
        *,
        tags: list[str] | None = None,
        status: str | None = None,
        agent: str | None = None,
    ) -> mcp_types.CallToolResult:
        """Call ``lithos_task_list`` (inbox intake, ``docs/plans/inbox.md`` §4.1).

        ``limit`` is enforced by the inbox tick (max-items-per-tick) rather
        than the server — ``lithos_task_list`` has no ``limit`` parameter.
        """
        args: dict[str, Any] = {}
        if tags is not None:
            args["tags"] = tags
        if status is not None:
            args["status"] = status
        if agent is not None:
            args["agent"] = agent
        return await self._call_lcma_tool("lithos_task_list", args)

    async def task_list_body(
        self,
        *,
        tags: list[str] | None = None,
        status: str | None = None,
        agent: str | None = None,
    ) -> dict[str, Any]:
        """Run ``task_list`` and decode the JSON body (``{"tasks": [...]}``)."""
        return self._result_json_dict(
            await self.task_list(tags=tags, status=status, agent=agent),
            operation="task_list",
        )

    async def task_claim(
        self,
        *,
        task_id: str,
        agent: str,
        aspect: str,
        ttl_minutes: int = 60,
    ) -> mcp_types.CallToolResult:
        """Call ``lithos_task_claim`` (inbox intake, ``docs/plans/inbox.md`` §4.1)."""
        return await self._call_lcma_tool(
            "lithos_task_claim",
            {
                "task_id": task_id,
                "aspect": aspect,
                "agent": agent,
                "ttl_minutes": ttl_minutes,
            },
        )

    async def task_claim_body(
        self,
        *,
        task_id: str,
        agent: str,
        aspect: str,
        ttl_minutes: int = 60,
    ) -> dict[str, Any]:
        """Run ``task_claim`` and decode the body (``{"success", "expires_at"}``)."""
        return self._result_json_dict(
            await self.task_claim(
                task_id=task_id, agent=agent, aspect=aspect, ttl_minutes=ttl_minutes
            ),
            operation="task_claim",
        )

    async def task_release(
        self,
        *,
        task_id: str,
        agent: str,
        aspect: str,
    ) -> mcp_types.CallToolResult:
        """Call ``lithos_task_release`` (inbox retry deferral, #292).

        Drops the tick's ``ingest`` claim on a task it is *not* completing
        so the task's claim state reflects reality while it waits out its
        retry backoff.  Completion never needs this — Lithos clears claims
        on ``lithos_task_complete``.
        """
        return await self._call_lcma_tool(
            "lithos_task_release",
            {"task_id": task_id, "aspect": aspect, "agent": agent},
        )

    async def task_release_body(
        self,
        *,
        task_id: str,
        agent: str,
        aspect: str,
    ) -> dict[str, Any]:
        """Run ``task_release`` and decode the JSON body (``{"success", …}``)."""
        return self._result_json_dict(
            await self.task_release(task_id=task_id, agent=agent, aspect=aspect),
            operation="task_release",
        )

    async def task_update(
        self,
        *,
        task_id: str,
        agent: str,
        metadata: dict[str, Any],
    ) -> mcp_types.CallToolResult:
        """Call ``lithos_task_update`` (inbox intake, ``docs/plans/inbox.md`` §7.3).

        Attaches the structured ``inbox_result`` payload before completion.
        ``metadata`` is applied as an additive per-key merge by the server.
        """
        return await self._call_lcma_tool(
            "lithos_task_update",
            {"task_id": task_id, "agent": agent, "metadata": metadata},
        )

    async def task_update_body(
        self,
        *,
        task_id: str,
        agent: str,
        metadata: dict[str, Any],
    ) -> dict[str, Any]:
        """Run ``task_update`` and decode the JSON body (``{"success", "message"}``)."""
        return self._result_json_dict(
            await self.task_update(task_id=task_id, agent=agent, metadata=metadata),
            operation="task_update",
        )

    async def call_tool(
        self, name: str, arguments: dict[str, Any] | None = None
    ) -> mcp_types.CallToolResult:
        """Call a Lithos MCP tool, lazily connecting on first use."""
        session = await self._ensure_connected()
        return await session.call_tool(name, arguments)

    async def list_tools(self) -> list[str]:
        """List the names of every tool the connected Lithos exposes.

        Used by the probe loop to assert the LCMA tool surface is
        present at deployment time (issue #69) — replacing the legacy
        per-call ``LCMAError("unknown_tool")`` latch with a probe-time
        gate.  Returns the tool names as an ordered list (MCP's
        ``tools/list`` ordering preserved).
        """
        session = await self._ensure_connected()
        result = await session.list_tools()
        return [tool.name for tool in result.tools]

    async def close(self) -> None:
        """Close the SSE connection if open."""
        if self._exit_stack is not None:
            await self._exit_stack.aclose()
            self._session = None
            self._exit_stack = None
            logger.info("Lithos SSE connection closed")

    @property
    def connected(self) -> bool:
        """Whether the client currently has an active connection."""
        return self._session is not None
