"""Integration test for inbox multi-profile fan-out (Inbox v1 slice 2).

Drives the full :class:`~influx.inbox.InboxTick` end-to-end through real
:class:`~influx.run_service.RunService` dispatches and a real
:class:`~influx.run_ledger.RunLedger` against the in-process
:class:`FakeLithosServer`.  Proves the slice-2 acceptance: an item clearing
N profiles produces N ``RunKind.INBOX`` ledger entries (one per profile)
from a single acquisition.

Only the URL acquisition and the filter scorer are stubbed (no network /
no LLM); the dispatch, write, ledger, and task lifecycle are real.
"""

from __future__ import annotations

import asyncio
from collections.abc import Generator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from influx.config import (
    AppConfig,
    ExtractionConfig,
    FeedbackConfig,
    InboxConfig,
    LithosConfig,
    NotificationsConfig,
    ProfileConfig,
    ProfileThresholds,
    PromptEntryConfig,
    PromptsConfig,
    ScheduleConfig,
    SecurityConfig,
)
from influx.coordinator import Coordinator
from influx.inbox import InboxTick
from influx.lithos_client import LithosClient
from influx.run_ledger import RunLedger
from influx.source import Candidate, ScoredCandidate
from influx.sources.inbox import InboxAcquisition
from tests.contract.test_lithos_client import FakeLithosServer

_URL = "https://example.com/article"
_PROFILES = ("ai-robotics", "web-tech", "ml-systems")


def _make_config(lithos_url: str) -> AppConfig:
    return AppConfig(
        lithos=LithosConfig(url=lithos_url),
        schedule=ScheduleConfig(cron="0 6 * * *", timezone="UTC"),
        profiles=[
            ProfileConfig(
                name=name,
                description=f"{name} profile",
                thresholds=ProfileThresholds(
                    relevance=7, full_text=100, deep_extract=100
                ),
            )
            for name in _PROFILES
        ],
        providers={},
        prompts=PromptsConfig(
            filter=PromptEntryConfig(text="x"),
            tier1_enrich=PromptEntryConfig(text="x"),
            tier3_extract=PromptEntryConfig(text="x"),
        ),
        notifications=NotificationsConfig(webhook_url="", timeout_seconds=5),
        security=SecurityConfig(allow_private_ips=True),
        extraction=ExtractionConfig(),
        feedback=FeedbackConfig(),
        inbox=InboxConfig(enabled=True),
    )


@pytest.fixture(scope="module")
def fake_lithos() -> Generator[FakeLithosServer, None, None]:
    server = FakeLithosServer()
    server.start()
    yield server
    server.stop()


@pytest.fixture(scope="module")
def fake_lithos_url(fake_lithos: FakeLithosServer) -> str:
    return f"http://127.0.0.1:{fake_lithos.port}/sse"


@pytest.fixture(autouse=True)
def _clear(fake_lithos: FakeLithosServer) -> None:
    fake_lithos.calls.clear()
    for queue in (
        fake_lithos.write_responses,
        fake_lithos.cache_lookup_responses,
        fake_lithos.list_responses,
        fake_lithos.task_create_responses,
        fake_lithos.task_complete_responses,
        fake_lithos.task_list_responses,
        fake_lithos.task_claim_responses,
        fake_lithos.task_update_responses,
    ):
        queue.clear()


def _acquisition() -> InboxAcquisition:
    return InboxAcquisition(
        source_url=_URL,
        url_hash="abc1234567",
        archive_path="inbox/2026/06/abc1234567.html",
        archive_missing=False,
        extracted_text="A sufficiently long article body to clear thin checks.",
        summary="A sufficiently long article body to clear thin checks.",
        text_flavour="html",
    )


def _clearing_scorer():
    async def _scorer(
        candidates: list[Candidate], profile: str, filter_prompt: str
    ) -> dict[str, ScoredCandidate]:
        return {
            c.item_id: ScoredCandidate(
                candidate=c, score=8, confidence=0.9, reason="r", filter_tags=()
            )
            for c in candidates
        }

    return _scorer


def _calls(fake: FakeLithosServer, tool: str) -> list[dict[str, Any]]:
    return [args for name, args in fake.calls if name == tool]


def test_fanout_produces_one_inbox_ledger_entry_per_clearing_profile(
    fake_lithos: FakeLithosServer,
    fake_lithos_url: str,
    tmp_path: Path,
) -> None:
    config = _make_config(fake_lithos_url)
    ledger = RunLedger(tmp_path)
    # One pending inbox task to claim.
    fake_lithos.task_list_responses.append(
        '{"tasks": [{"id": "task-1", "metadata": '
        '{"kind": "url", "url": "' + _URL + '", "submitted_by": "agent:test"}}]}'
    )

    tick = InboxTick(
        config=config,
        coordinator=Coordinator(),
        probe_loop=None,
        ledger=ledger,
        client_factory=lambda: LithosClient(url=fake_lithos_url),
    )

    with (
        patch("influx.inbox.acquire_inbox_bytes", return_value=_acquisition()),
        patch(
            "influx.inbox.make_default_batch_scorer", return_value=_clearing_scorer()
        ),
    ):
        asyncio.run(tick.execute())

    # One real RunKind.INBOX ledger entry per clearing profile.
    recent = ledger.recent(limit=10)
    assert len(recent) == 3
    assert {e["kind"] for e in recent} == {"inbox"}
    assert {e["profile"] for e in recent} == set(_PROFILES)
    assert all(e["sources_checked"] == 1 for e in recent)

    # Three real writes (the canonical note + per-profile merge attempts).
    assert len(_calls(fake_lithos, "lithos_write")) == 3

    # The task was claimed and completed with a multi-profile outcome.
    complete_calls = _calls(fake_lithos, "lithos_task_complete")
    inbox_complete = [c for c in complete_calls if c["agent"] == "influx-inbox"]
    assert len(inbox_complete) == 1
    assert "ingested into 3 profile(s)" in inbox_complete[0]["outcome"]
    # No retrieval feedback on the wire: Lithos would drop it (no receipt).
    assert inbox_complete[0]["cited_nodes"] is None

    # Each profile's entry names the note it wrote (Lithos returns ``id``).
    results = [
        c["metadata"]["inbox_result"]
        for c in _calls(fake_lithos, "lithos_task_update")
        if "inbox_result" in c.get("metadata", {})
    ]
    assert len(results) == 1
    note_ids = [results[0]["per_profile"][p]["note_id"] for p in _PROFILES]
    assert all(isinstance(n, str) and n.startswith("note-auto-") for n in note_ids)
    # The canonical note is also recorded at the top level for submitters.
    assert results[0]["note_id"] == note_ids[0]


def test_local_pdf_fanout_with_synthetic_source_url(
    fake_lithos: FakeLithosServer,
    fake_lithos_url: str,
    tmp_path: Path,
) -> None:
    """A local PDF fans out to N profiles; the synthetic inbox-pdf:sha256:
    source URL flows through real writes + ledger (Inbox v2 §16)."""
    import hashlib

    pdf_root = tmp_path / "pdfs"
    pdf_root.mkdir()
    pdf_bytes = b"%PDF-1.4 a local research paper body"
    pdf_path = pdf_root / "paper.pdf"
    pdf_path.write_bytes(pdf_bytes)
    sha = hashlib.sha256(pdf_bytes).hexdigest()

    config = _make_config(fake_lithos_url)
    config = config.model_copy(
        update={"inbox": config.inbox.model_copy(update={"pdf_root": str(pdf_root)})}
    )
    config.storage.archive_dir = str(tmp_path / "archive")
    ledger = RunLedger(tmp_path)
    fake_lithos.task_list_responses.append(
        '{"tasks": [{"id": "task-pdf", "metadata": '
        '{"kind": "pdf", "local_path": "'
        + str(pdf_path)
        + '", "submitted_by": "agent:test"}}]}'
    )

    tick = InboxTick(
        config=config,
        coordinator=Coordinator(),
        probe_loop=None,
        ledger=ledger,
        client_factory=lambda: LithosClient(url=fake_lithos_url),
    )

    # Real acquire_inbox_pdf (real sha256 + archive copy); only the PDF text
    # extraction and the filter scorer are stubbed.
    class _Extraction:
        text = "A sufficiently long extracted PDF body to clear thin checks."

    with (
        patch("influx.sources.inbox.extract_pdf", return_value=_Extraction()),
        patch(
            "influx.inbox.make_default_batch_scorer", return_value=_clearing_scorer()
        ),
    ):
        asyncio.run(tick.execute())

    recent = ledger.recent(limit=10)
    assert len(recent) == 3
    assert {e["kind"] for e in recent} == {"inbox"}

    writes = _calls(fake_lithos, "lithos_write")
    assert len(writes) == 3
    # The synthetic content-hash source URL reached the real write layer.
    assert all(w["source_url"] == f"inbox-pdf:sha256:{sha}" for w in writes)

    # The PDF was archive-copied under the inbox-pdf subtree by content hash.
    archived = list((tmp_path / "archive" / "inbox-pdf").rglob(f"{sha}.pdf"))
    assert len(archived) == 1
    assert archived[0].read_bytes() == pdf_bytes

    inbox_complete = [
        c
        for c in _calls(fake_lithos, "lithos_task_complete")
        if c["agent"] == "influx-inbox"
    ]
    assert len(inbox_complete) == 1
    assert "ingested into 3 profile(s)" in inbox_complete[0]["outcome"]


def _failing_scorer():
    """Every profile's filter call raises — the all-profile 402 outage shape."""

    async def _scorer(
        candidates: list[Candidate], profile: str, filter_prompt: str
    ) -> dict[str, ScoredCandidate]:
        raise RuntimeError("filter slot HTTP 402")

    return _scorer


def test_all_profile_filter_failure_defers_task_over_real_client(
    fake_lithos: FakeLithosServer,
    fake_lithos_url: str,
    tmp_path: Path,
) -> None:
    """#292 end-to-end over the real ``LithosClient``: an item no profile
    could score is left ``open`` with its retry state written and the claim
    released — no write, no ledger entry, and above all no ``task_complete``
    calling it filtered-out."""
    config = _make_config(fake_lithos_url)
    ledger = RunLedger(tmp_path)
    fake_lithos.task_list_responses.append(
        '{"tasks": [{"id": "task-1", "metadata": '
        '{"kind": "url", "url": "' + _URL + '", "submitted_by": "agent:test"}}]}'
    )

    tick = InboxTick(
        config=config,
        coordinator=Coordinator(),
        probe_loop=None,
        ledger=ledger,
        client_factory=lambda: LithosClient(url=fake_lithos_url),
    )

    with (
        patch("influx.inbox.acquire_inbox_bytes", return_value=_acquisition()),
        patch("influx.inbox.make_default_batch_scorer", return_value=_failing_scorer()),
    ):
        asyncio.run(tick.execute())

    assert ledger.recent(limit=10) == []
    assert _calls(fake_lithos, "lithos_write") == []
    assert [
        c
        for c in _calls(fake_lithos, "lithos_task_complete")
        if c["agent"] == "influx-inbox"
    ] == []

    updates = _calls(fake_lithos, "lithos_task_update")
    assert len(updates) == 1
    retry = updates[0]["metadata"]["inbox_retry"]
    assert retry["reason"] == "filter_unavailable"
    assert retry["attempts"] == 1
    assert "not_before" in retry

    assert _calls(fake_lithos, "lithos_task_release") == [
        {"task_id": "task-1", "aspect": "ingest", "agent": "influx-inbox"}
    ]


def test_forced_full_tier_item_is_written_below_every_threshold(
    fake_lithos: FakeLithosServer,
    fake_lithos_url: str,
    tmp_path: Path,
) -> None:
    """ADR 0002 done-when: ``force`` + ``tier: "full"`` on an arXiv URL writes
    a full-text note even though its best score (6) clears no profile, and
    the task outcome says the override was applied."""
    arxiv_url = "https://arxiv.org/abs/1705.05363"
    body = "Full paper text about curiosity-driven exploration. " * 20
    acquisition = InboxAcquisition(
        source_url=arxiv_url,
        url_hash="f00dfeed12",
        archive_path="inbox/2026/10/f00dfeed12.pdf",
        archive_missing=False,
        extracted_text=body,
        summary="We formulate curiosity as the error in predicting consequences.",
        text_flavour="pdf",
        extracted_title="Curiosity-driven Exploration by Self-supervised Prediction",
        identity_tags=("arxiv-id:1705.05363",),
        text_tag="text:pdf",
    )

    async def _one_profile_scores_six(
        candidates: list[Candidate], profile: str, filter_prompt: str
    ) -> dict[str, ScoredCandidate]:
        if profile != "web-tech":
            return {}
        return {
            c.item_id: ScoredCandidate(
                candidate=c, score=6, confidence=1.0, reason="tangential"
            )
            for c in candidates
        }

    config = _make_config(fake_lithos_url)
    ledger = RunLedger(tmp_path)
    fake_lithos.task_list_responses.append(
        '{"tasks": [{"id": "task-f", "metadata": {"kind": "url", "url": "'
        + arxiv_url
        + '", "submitted_by": "agent:test", "force": true, "tier": "full"}}]}'
    )
    tick = InboxTick(
        config=config,
        coordinator=Coordinator(),
        probe_loop=None,
        ledger=ledger,
        client_factory=lambda: LithosClient(url=fake_lithos_url),
    )

    with (
        patch("influx.inbox.acquire_inbox_arxiv", return_value=acquisition),
        patch(
            "influx.inbox.make_default_batch_scorer",
            return_value=_one_profile_scores_six,
        ),
    ):
        asyncio.run(tick.execute())

    writes = _calls(fake_lithos, "lithos_write")
    assert len(writes) == 1
    tags = writes[0]["tags"]
    for tag in (
        "profile:web-tech",
        "influx:forced",
        "full-text",
        "arxiv-id:1705.05363",
        "text:pdf",
    ):
        assert tag in tags
    assert "## Full Text" in writes[0]["content"]
    assert "Forced by submitter agent:test" in writes[0]["content"]

    recent = ledger.recent(limit=10)
    assert [(e["kind"], e["profile"]) for e in recent] == [("inbox", "web-tech")]

    inbox_complete = [
        c
        for c in _calls(fake_lithos, "lithos_task_complete")
        if c["agent"] == "influx-inbox"
    ]
    assert len(inbox_complete) == 1
    outcome = inbox_complete[0]["outcome"]
    assert "forced: web-tech (score 6 below threshold 7)" in outcome
    assert "tier full achieved: full_text" in outcome

    updates = [
        c["metadata"]["inbox_result"]
        for c in _calls(fake_lithos, "lithos_task_update")
        if "inbox_result" in c.get("metadata", {})
    ]
    assert updates[0]["override"]["forced_profile"] == "web-tech"
    assert updates[0]["per_profile"]["web-tech"]["forced"] is True
