"""Inbox manual-submission orchestrator (``docs/plans/inbox.md``).

The InboxTick is a scheduler-side orchestrator that sits *above* the Run
layer.  It claims pending InboxTasks (Lithos tasks tagged
``influx:inbox``), acquires each submitted URL once, scores it with the
existing :class:`~influx.filter.Filter`, and dispatches a real
single-Profile :class:`~influx.run_service.RunService` execution with
``RunKind.INBOX`` for each clearing profile.  It is NOT a ``Run``: it
never calls ``RunLedger.start`` for itself and produces no
``ProfileRunResult``.

The per-Profile dispatch reuses the unchanged Run pipeline by *injecting*
a single-item :data:`~influx.run.ItemProvider` — there is no parallel
ingestion pipeline.  See §5.3 of the plan.

**Scope.** A URL is scored against *every* enabled profile (§5/§8) and
dispatched to each that clears its threshold, merging into one canonical
note via the existing ``write_note`` path.  Each dispatch holds the
per-Profile coordinator lock (so inbox never overlaps a scheduled Run for
the same profile); when every clearing profile is busy the item is left
for a later tick.  A resubmitted URL is a cache-hit replay (§6): only the
*complement* (profiles that have neither ingested it nor been suppressed)
is re-scored, which is how a busy-skipped profile is picked up on a later
tick (§10).
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from influx import metrics
from influx.config import AppConfig, InboxConfig, ProfileThresholds
from influx.coordinator import Coordinator, ProfileBusyError, RunKind
from influx.dedup import cache_hit_document
from influx.errors import LCMAError, LithosError
from influx.feedback import build_filter_prompt
from influx.filter import make_default_batch_scorer
from influx.inbox_overrides import (
    NO_OVERRIDES,
    InboxOverrides,
    InvalidInboxOverride,
    effective_thresholds,
    override_block,
    parse_inbox_overrides,
    tier_achieved,
)
from influx.lithos_client import AgentIdentity, LithosClient
from influx.notes import parse_note, parse_profile_relevance
from influx.run import ItemProvider, RunOutcome, RunPlan
from influx.run_service import RunService
from influx.source import BoundScoredCandidate, Candidate, ScoredCandidate
from influx.sources.inbox import (
    InboxAcquisition,
    acquire_inbox_arxiv,
    acquire_inbox_bytes,
    acquire_inbox_pdf,
    build_inbox_note_item,
)
from influx.storage import ArchivePathError, resolve_within_root
from influx.urls import (
    arxiv_canonical_url,
    arxiv_id_from_submission_url,
    normalise_url,
)

if TYPE_CHECKING:
    from influx.run_ledger import RunLedger

logger = logging.getLogger(__name__)

_SOURCE_TAG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
# Submitter ids are free-text agent identifiers (e.g. ``daily-report:ai-news``,
# ``manual:<user>``) so colons are allowed, but the value reaches a Lithos
# note tag — strip anything outside a conservative charset to keep tags
# single-token and free of control characters (§3.2 / §13.2).
_SUBMITTER_STRIP_RE = re.compile(r"[^A-Za-z0-9:._-]+")
_DEFAULT_SOURCE_TAG = "inbox"
_CLAIM_ASPECT = "ingest"
_ALLOWED_URL_SCHEMES = ("http", "https")
_REJECTED_TAG_PREFIX = "influx:rejected:"
# Cap source identifiers in the per-item summary log so a pathological URL
# can't bloat the line; the full value still rides in the ``extra`` field.
_LOG_SOURCE_MAX = 200
# #292: task-metadata key under which a deferred item's retry state lives
# (``{"reason", "attempts", "last_attempt_at", "not_before"}``).  Written via
# ``task_update`` (additive per-key merge) and read back from ``task_list``
# on later ticks; an operator clears it (``metadata={"inbox_retry": null}``)
# to force an immediate retry.
_RETRY_METADATA_KEY = "inbox_retry"
_RETRY_REASON_FILTER_UNAVAILABLE = "filter_unavailable"


def _log_source(value: object) -> str:
    """Render a source_url / local_path for a log message, length-capped."""
    text = str(value)
    if len(text) <= _LOG_SOURCE_MAX:
        return text
    return text[: _LOG_SOURCE_MAX - 1] + "…"


def _valid_source_tag(tag: str) -> bool:
    """Conservative slug check for a submitter-provided ``source_tag`` (§13.1)."""
    return bool(_SOURCE_TAG_RE.match(tag))


def _sanitise_submitter(value: str) -> str:
    """Reduce a submitter id to a safe, single-token tag value (≤64 chars)."""
    cleaned = _SUBMITTER_STRIP_RE.sub("-", value).strip("-")[:64]
    return cleaned or "unknown"


def _owned_retry_state(metadata: object) -> dict[str, Any] | None:
    """The task's ``inbox_retry`` block **if Influx wrote it**, else ``None``.

    Task metadata is submitter-supplied, so a block is trusted only when it is
    well-formed and carries our ``filter_unavailable`` reason with a valid
    non-negative ``attempts`` count.  Anything else — absent, foreign reason,
    malformed — is ignored *wholesale*: neither its attempt count nor its
    ``not_before`` is honoured, so a stray block can never strand a task or
    pre-spend its retry budget.  Both readers below share this predicate.
    """
    if not isinstance(metadata, dict):
        return None
    state = metadata.get(_RETRY_METADATA_KEY)
    if not isinstance(state, dict):
        return None
    if state.get("reason") != _RETRY_REASON_FILTER_UNAVAILABLE:
        return None
    attempts = state.get("attempts")
    if isinstance(attempts, bool) or not isinstance(attempts, int) or attempts < 0:
        return None
    return state


def _retry_attempts(metadata: dict[str, Any]) -> int:
    """Deferred filter-unavailable attempts already recorded on the task (#292);
    zero for a fresh item (see :func:`_owned_retry_state`)."""
    state = _owned_retry_state(metadata)
    return 0 if state is None else int(state["attempts"])


def _retry_due(task: dict[str, Any], now: datetime) -> bool:
    """``True`` unless an Influx-owned ``inbox_retry.not_before`` is still in the
    future (#292).

    Only a block :func:`_owned_retry_state` accepts is consulted, and within
    it any unparseable / naive timestamp counts as due (naive is read as
    UTC): a corrupt or foreign backoff stamp must never strand a task.
    """
    state = _owned_retry_state(task.get("metadata") if isinstance(task, dict) else None)
    raw = state.get("not_before") if state is not None else None
    if not isinstance(raw, str):
        return True
    try:
        not_before = datetime.fromisoformat(raw)
    except ValueError:
        return True
    if not_before.tzinfo is None:
        not_before = not_before.replace(tzinfo=UTC)
    return not_before <= now


def _backoff_minutes(attempt: int, *, base: int, cap: int) -> int:
    """Wait before deferred attempt *attempt* + 1: ``base * 2**(attempt-1)``, capped.

    The exponent is clamped so an operator-set huge retry budget cannot
    drive an absurd power — the cap binds long before 2**40 anyway.
    """
    return min(base * 2 ** min(attempt - 1, 40), cap)


def _record_tags(
    store: dict[str, list[str]], profile: str, item: dict[str, Any]
) -> None:
    store[profile] = list(item.get("tags") or [])


def _extract_note_id(body: dict[str, Any]) -> str | None:
    """Pull the hit's note id out of a ``lithos_cache_lookup`` body."""
    doc = cache_hit_document(body)
    if doc is None:
        return None
    note_id = doc.get("id")
    return note_id if isinstance(note_id, str) and note_id else None


# ── Seam: single-item provider + per-Profile dispatch ───────────────


def make_inbox_item_provider(
    *,
    scored: ScoredCandidate,
    acquired: InboxAcquisition,
    source_tag: str,
    submitted_by: str,
    title_hint: str | None,
    config: AppConfig,
    thresholds: ProfileThresholds | None = None,
    forced: bool = False,
    on_built: Callable[[dict[str, Any]], None] | None = None,
) -> ItemProvider:
    """Build a single-item :data:`ItemProvider` for one (item, profile).

    Yields exactly one already-scored :class:`BoundScoredCandidate` whose
    ``acquire`` closure returns the prebuilt ``ProfileItem`` from the shared
    acquisition — so the unchanged Run Acquire/Ingest stages run the
    cache-lookup + write + merge + LCMA wiring without modification.  The
    rendered ``filter_prompt`` is ignored: filtering already happened at
    tick level.  *thresholds* / *forced* carry a submitter override into the
    builder (ADR 0002); *on_built* sees the built item, which is how the
    tick learns which tiers the note actually got.
    """

    async def _provider(
        profile: str,
        kind: RunKind,
        date_window: dict[str, str | int] | None,
        filter_prompt: str,
    ) -> list[BoundScoredCandidate]:
        async def _acquire() -> dict[str, Any] | None:
            item = build_inbox_note_item(
                acquired=acquired,
                profile_name=profile,
                score=scored.score,
                confidence=scored.confidence,
                reason=scored.reason,
                filter_tags=scored.filter_tags,
                source_tag=source_tag,
                submitted_by=submitted_by,
                title_hint=title_hint,
                config=config,
                thresholds=thresholds,
                forced=forced,
            )
            if item is not None and on_built is not None:
                on_built(item)
            return item

        return [
            BoundScoredCandidate(
                scored=scored,
                acquire=_acquire,
                source_label="inbox",
            )
        ]

    return _provider


async def dispatch_profile(
    profile: str,
    *,
    scored: ScoredCandidate,
    acquired: InboxAcquisition,
    source_tag: str,
    submitted_by: str,
    title_hint: str | None,
    config: AppConfig,
    probe_loop: Any | None,
    ledger: RunLedger | None,
    run_id: str,
    thresholds: ProfileThresholds | None = None,
    forced: bool = False,
    on_built: Callable[[dict[str, Any]], None] | None = None,
) -> RunOutcome:
    """Dispatch one real single-Profile ``RunKind.INBOX`` Run for this item.

    The first dispatch for a URL creates the canonical note; later profiles
    (slice 2+) hit ``cache_lookup`` and merge via ``write_note``.
    ``skip_repair=False``, ``skip_cache_hits=False``, ``notify=True`` per
    §11.2.
    """
    provider = make_inbox_item_provider(
        scored=scored,
        acquired=acquired,
        source_tag=source_tag,
        submitted_by=submitted_by,
        title_hint=title_hint,
        config=config,
        thresholds=thresholds,
        forced=forced,
        on_built=on_built,
    )
    service = RunService(
        config=config,
        item_provider=provider,
        probe_loop=probe_loop,
        ledger=ledger,
    )
    plan = RunPlan(
        profile=profile,
        kind=RunKind.INBOX,
        skip_repair=False,
        skip_cache_hits=False,
        notify=True,
    )
    return await service.execute(plan, run_id=run_id)


# ── Orchestrator ────────────────────────────────────────────────────


@dataclass
class InboxStatus:
    """Mutable snapshot of inbox-tick state for the ``/status`` endpoint.

    Written by the tick, read by the ``/status`` handler — so ``/status``
    never issues a per-request ``lithos_task_list`` (FR-HTTP-7, §13.6).
    ``pending`` is the open-task count as of the last tick's list call.
    """

    enabled: bool = False
    pending: int = 0
    in_flight: int = 0
    # Open tasks the last tick left alone because their filter-unavailable
    # retry backoff (#292) had not elapsed; a subset of ``pending``.
    awaiting_retry: int = 0
    last_tick_at: str | None = None
    last_tick_outcome: str | None = None

    def snapshot(self) -> dict[str, Any]:
        # ``last_tick_outcome`` reflects the most recently *completed* tick; it
        # is unchanged while a tick is in progress (``in_flight > 0``).
        return {
            "enabled": self.enabled,
            "pending": self.pending,
            "in_flight": self.in_flight,
            "awaiting_retry": self.awaiting_retry,
            "last_tick_at": self.last_tick_at,
            "last_tick_outcome": self.last_tick_outcome,
        }


@dataclass(frozen=True)
class _ItemOutcome:
    """Internal per-item result used to build the task completion."""

    outcome: str
    cited_nodes: list[str]
    inbox_result: dict[str, Any]
    # The bounded ``inbox_items_processed`` outcome label for this item, reused
    # for the per-item operational summary log so it matches the metric.
    metric_outcome: str
    # Profiles the item was actually ingested into (empty for terminal /
    # filtered / cache-hit outcomes); surfaced in the per-item summary log.
    ingested_profiles: tuple[str, ...] = ()


@dataclass(frozen=True)
class _ProfileScore:
    """One profile's filter result for an inbox item (pre-dispatch).

    ``scored`` is the raw :class:`ScoredCandidate` from the filter model
    (carrying the 1–10 score regardless of threshold), or ``None`` when the
    model omitted the item.  ``error`` is ``True`` when the filter call
    raised — kept distinct so a per-profile filter failure isolates to that
    profile rather than sinking the whole item (§5.5).
    """

    name: str
    threshold: int
    scored: ScoredCandidate | None
    error: bool

    @property
    def clears(self) -> bool:
        return self.scored is not None and self.scored.score >= self.threshold


@dataclass(frozen=True)
class _DispatchTarget:
    """One profile an inbox item is dispatched to.

    ``forced_why`` is set only for the host a ``force`` submission put below
    every threshold (ADR 0002), e.g. ``"score 6 below threshold 7"``.
    """

    name: str
    scored: ScoredCandidate
    forced_why: str | None = None

    @property
    def forced(self) -> bool:
        return self.forced_why is not None


def _forced_target(
    scored_profiles: list[_ProfileScore],
    candidate: Candidate,
    submitted_by: str,
) -> _DispatchTarget | None:
    """The profile a ``force`` submission is hosted on when none cleared.

    The top scorer, ties going to config order.  When the model scored the
    item for no profile, the first profile whose filter call worked hosts it
    at score 0.  The reason says it was forced, so the note's Profile
    Relevance entry does not read as a pass on merit.
    """
    ranked = [(ps.scored, ps) for ps in scored_profiles if ps.scored is not None]
    if ranked:
        scored, host = max(ranked, key=lambda pair: pair[0].score)
        why = f"score {scored.score} below threshold {host.threshold}"
    else:
        fallback = next((ps for ps in scored_profiles if not ps.error), None)
        if fallback is None:
            return None
        host = fallback
        scored = ScoredCandidate(
            candidate=candidate, score=0, confidence=1.0, reason=""
        )
        why = "not scored by any profile"
    reason = f"Forced by submitter {submitted_by} ({why}). {scored.reason}".rstrip()
    return _DispatchTarget(
        name=host.name, scored=replace(scored, reason=reason), forced_why=why
    )


def _select_targets(
    scored_profiles: list[_ProfileScore],
    *,
    overrides: InboxOverrides,
    cache_note_id: str | None,
    candidate: Candidate,
    submitted_by: str,
) -> list[_DispatchTarget]:
    """The profiles to dispatch to: every clearing one, else the forced host.

    ``force`` only applies to a new item; an existing note needs nothing
    forced (ADR 0002).  Empty means filtered out.
    """
    clearing = [
        _DispatchTarget(name=ps.name, scored=ps.scored)
        for ps in scored_profiles
        if ps.clears and ps.scored is not None
    ]
    if clearing or not overrides.force or cache_note_id is not None:
        return clearing
    forced = _forced_target(scored_profiles, candidate, submitted_by)
    return [forced] if forced is not None else []


@dataclass
class _Dispatches:
    """What the per-profile dispatch loop produced for one item."""

    dispatched: dict[str, tuple[RunOutcome, str]] = field(default_factory=dict)
    busy: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)
    # Tags of each built note item, recorded only when an override was
    # requested (to report which tiers the note actually got).
    built_tags: dict[str, list[str]] = field(default_factory=dict)


def _override_report(
    overrides: InboxOverrides,
    forced_target: _DispatchTarget | None,
    built_tags: dict[str, list[str]],
    ingested_names: list[str],
) -> tuple[str, dict[str, Any] | None]:
    """Outcome-string suffix and ``inbox_result.override`` for a dispatched item.

    ``("", None)`` when no override was requested, so feed-style results are
    unchanged.
    """
    if not overrides.requested:
        return "", None
    # Each successful write replaces the canonical note's sections and
    # Influx-owned tags, so the last ingested build is what persisted.
    achieved = next(
        (
            tier_achieved(built_tags[n])
            for n in reversed(ingested_names)
            if n in built_tags
        ),
        None,
    )
    suffix = ""
    forced_written = False
    if forced_target is not None:
        forced_written = forced_target.name in ingested_names
        suffix += f"; forced: {forced_target.name} ({forced_target.forced_why})"
        if not forced_written:
            suffix += " not ingested"
    if overrides.tier is not None and achieved is not None:
        suffix += f"; tier {overrides.tier} achieved: {achieved}"
    block = override_block(
        overrides,
        forced_profile=forced_target.name if forced_target is not None else None,
        forced=forced_written,
        tier_achieved=achieved,
    )
    return suffix, block


@dataclass(frozen=True)
class _FilterUnavailable:
    """Signal from :meth:`InboxTick._ingest_item`: no verdict was possible (#292).

    Every candidate profile's filter call raised, so the item was neither
    cleared nor rejected — completing it as ``filtered_out`` would assert a
    verdict the model never gave.  :meth:`InboxTick._process_task` turns this
    into a deferred retry (backoff recorded in task metadata) or, once the
    retry budget is spent, an explicit ``filter_unavailable`` terminal
    outcome.
    """

    acquired: InboxAcquisition
    scored_profiles: list[_ProfileScore]
    cache_note_id: str | None
    started: float


# What ``_ingest_item`` (and the per-kind wrappers) hand back to
# ``_process_task``: a completable outcome, the #292 no-verdict signal, or
# ``None`` for "already completed terminally / skip this tick".
_IngestResult = _ItemOutcome | _FilterUnavailable | None


@dataclass
class InboxTick:
    """One execution of the inbox-tick orchestrator.

    Built once in the service layer with the shared coordinator, probe
    loop, and run ledger; :meth:`execute` is invoked on the inbox poll
    cadence.  ``client_factory`` allows tests to inject a fake
    :class:`LithosClient`.
    """

    config: AppConfig
    # Shared per-Profile lock authority — each dispatch is wrapped in
    # ``coordinator.hold(profile)`` so inbox Runs never overlap scheduled /
    # manual / backfill Runs for the same profile (FR-SCHED-2/3).
    coordinator: Coordinator
    probe_loop: Any | None = None
    ledger: RunLedger | None = None
    client_factory: Callable[[], LithosClient] | None = None
    # Shared snapshot the /status handler reads (FR-HTTP-7); the tick writes
    # pending / in_flight / last_tick_* here so /status never lists tasks.
    status: InboxStatus | None = None

    def _make_client(self) -> LithosClient:
        if self.client_factory is not None:
            return self.client_factory()
        # The tick claims, updates and completes as ``[inbox] agent_id``.
        return LithosClient(
            url=self.config.lithos.url,
            transport=self.config.lithos.transport,
            extra_agents=(AgentIdentity(self.config.inbox.agent_id, "Influx Inbox"),),
        )

    async def execute(self) -> None:
        """List → claim → process pending InboxTasks for this tick.

        Gated on the same ``lithos_circuit_open`` latch scheduled runs use
        (§12): when Lithos is unhealthy the tick performs no list/claim/
        dispatch.  Per-item failures are isolated — one bad item never
        aborts the rest of the tick.
        """
        status = self.status
        if status is not None:
            status.last_tick_at = datetime.now(UTC).isoformat()

        probe = self.probe_loop
        circuit_open = getattr(probe, "lithos_circuit_open", None)
        if circuit_open is not None and circuit_open():
            logger.info("inbox tick skipped: lithos circuit open")
            if status is not None:
                status.last_tick_outcome = "skipped: lithos circuit open"
            return

        metrics.inbox_tick_started().add(1)
        client = self._make_client()
        tick_outcome = "success"
        try:
            try:
                body = await client.task_list_body(
                    tags=[InboxConfig.TASK_TAG],
                    status="open",
                )
            except (LithosError, LCMAError):
                logger.warning("inbox task_list failed; skipping tick", exc_info=True)
                metrics.inbox_task_call_failures().add(1, {"phase": "list"})
                if status is not None:
                    status.last_tick_outcome = "error: task_list failed"
                return

            all_tasks = list(body.get("tasks", []))
            # #292: tasks waiting out a filter-unavailable backoff are left
            # unclaimed this tick — and filtered *before* the per-tick slice
            # so they never crowd out fresh submissions.
            now = datetime.now(UTC)
            due_tasks = [t for t in all_tasks if _retry_due(t, now)]
            awaiting_retry = len(all_tasks) - len(due_tasks)
            if status is not None:
                status.pending = len(all_tasks)
                status.awaiting_retry = awaiting_retry
            if awaiting_retry:
                logger.debug(
                    "inbox tick: %d item(s) waiting on filter retry backoff",
                    awaiting_retry,
                )
            tasks = due_tasks[: self.config.inbox.max_items_per_tick]
            # Record the full open backlog returned by task_list (not just the
            # processed slice) so queue pressure is observable (#212); the
            # per-tick processed count is ``inbox_tasks_claimed``.  Both are
            # monotonic counters — compare their per-tick *deltas*
            # (e.g. ``increase(listed) - increase(claimed)`` over the poll
            # window), not raw cumulative totals.
            metrics.inbox_tasks_listed().add(len(all_tasks))

            for task in tasks:
                if status is not None:
                    status.in_flight += 1
                try:
                    await self._process_task(task, client)
                except Exception:  # noqa: BLE001 — per-item failure isolation (§5.5)
                    # A crash before _complete leaves the claim to expire and
                    # the task ``open``; a later tick re-claims it.  Re-ingest
                    # is safe because ``lithos_write`` dedupes on source_url.
                    tick_outcome = "error"
                    logger.exception(
                        "inbox item processing crashed task_id=%s",
                        task.get("id") if isinstance(task, dict) else "<?>",
                    )
                finally:
                    if status is not None:
                        status.in_flight -= 1
            if status is not None:
                status.last_tick_outcome = tick_outcome
        finally:
            await client.close()

    async def _process_task(self, task: dict[str, Any], client: LithosClient) -> None:
        """Claim and process one InboxTask end-to-end."""
        task_id = str(task.get("id") or "")
        if not task_id:
            return
        agent = self.config.inbox.agent_id

        # ── Claim ──────────────────────────────────────────────────
        try:
            claim = await client.task_claim_body(
                task_id=task_id, agent=agent, aspect=_CLAIM_ASPECT
            )
        except (LithosError, LCMAError):
            logger.warning("inbox claim failed task_id=%s", task_id, exc_info=True)
            metrics.inbox_task_call_failures().add(1, {"phase": "claim"})
            return
        if not claim.get("success"):
            # Already claimed by another influx instance — skip silently.
            return
        metrics.inbox_tasks_claimed().add(1)

        # ── Parse + validate metadata ──────────────────────────────
        metadata = task.get("metadata") or {}
        kind = metadata.get("kind")
        submitted_by = _sanitise_submitter(
            str(metadata.get("submitted_by") or "unknown")
        )
        title_hint = metadata.get("title")
        summary_hint = metadata.get("summary")
        source_tag = metadata.get("source_tag") or _DEFAULT_SOURCE_TAG
        try:
            overrides = parse_inbox_overrides(metadata)
        except InvalidInboxOverride as exc:
            await self._complete_terminal(
                client,
                task_id,
                outcome=f"error: invalid submission ({exc})",
                metric_outcome="invalid_submission",
                inbox_result={
                    "kind": kind,
                    "error": "invalid_override",
                    "field": exc.field,
                },
            )
            return

        if kind == "url":
            result = await self._process_url_task(
                client,
                task_id,
                url=metadata.get("url"),
                submitted_by=submitted_by,
                title_hint=title_hint,
                summary_hint=summary_hint,
                source_tag=source_tag,
                overrides=overrides,
            )
        elif kind == "pdf":
            result = await self._process_pdf_task(
                client,
                task_id,
                local_path=metadata.get("local_path"),
                submitted_by=submitted_by,
                title_hint=title_hint,
                summary_hint=summary_hint,
                source_tag=source_tag,
                overrides=overrides,
            )
        else:
            await self._complete_terminal(
                client,
                task_id,
                outcome="error: invalid submission (kind must be 'url' or 'pdf')",
                metric_outcome="invalid_submission",
                inbox_result={"kind": kind, "error": "invalid_submission"},
            )
            return

        # ``_process_*_task`` returns ``None`` either because it already
        # completed the task terminally (validation error) or as the
        # skip-this-tick signal (every clearing profile busy): in both cases
        # leave completion alone here.  A real per-item outcome is completed.
        if result is None:
            return
        if isinstance(result, _FilterUnavailable):
            await self._resolve_filter_unavailable(client, task_id, metadata, result)
            return
        if overrides.requested and "override" not in result.inbox_result:
            # Paths that dispatched nothing (filtered out, cache hit) still
            # tell the submitter their override was seen but not applied.
            result = replace(
                result,
                inbox_result={
                    **result.inbox_result,
                    "override": override_block(overrides),
                },
            )
        await self._complete(client, task_id, result)

    async def _process_url_task(
        self,
        client: LithosClient,
        task_id: str,
        *,
        url: Any,
        submitted_by: str,
        title_hint: str | None,
        summary_hint: str | None,
        source_tag: str,
        overrides: InboxOverrides = NO_OVERRIDES,
    ) -> _IngestResult:
        """Validate a ``kind="url"`` submission and ingest it (v1 path).

        Returns the per-item outcome, or ``None`` when the task was already
        completed terminally (validation error) or should be skipped this
        tick (profile busy).  A ``tier: "full"`` arXiv URL is acquired the
        way the scheduled arXiv source does it (ADR 0002) and looked up by
        its canonical abs URL.
        """
        if not isinstance(url, str) or not url:
            await self._complete_terminal(
                client,
                task_id,
                outcome="error: invalid submission (kind 'url' needs a url)",
                metric_outcome="invalid_submission",
                inbox_result={"source_url": url, "error": "invalid_submission"},
            )
            return None
        if urlparse(url).scheme not in _ALLOWED_URL_SCHEMES:
            await self._complete_terminal(
                client,
                task_id,
                outcome="error: invalid_url_scheme (only http/https accepted)",
                metric_outcome="invalid_submission",
                inbox_result={"source_url": url, "error": "invalid_url_scheme"},
            )
            return None
        if not _valid_source_tag(source_tag):
            await self._complete_terminal(
                client,
                task_id,
                outcome="error: invalid_source_tag",
                metric_outcome="invalid_source_tag",
                inbox_result={"source_url": url, "error": "invalid_source_tag"},
            )
            return None

        arxiv_id = (
            arxiv_id_from_submission_url(url) if overrides.tier == "full" else None
        )
        if arxiv_id is not None:
            source_url = arxiv_canonical_url(arxiv_id)
            acquire = partial(
                acquire_inbox_arxiv,
                arxiv_id,
                config=self.config,
                summary_hint=summary_hint,
            )
        else:
            source_url = normalise_url(url)
            acquire = partial(
                acquire_inbox_bytes, url, config=self.config, summary_hint=summary_hint
            )
        return await self._ingest_item(
            client=client,
            source_url=source_url,
            acquire=acquire,
            submitted_by=submitted_by,
            title_hint=title_hint,
            source_tag=source_tag,
            overrides=overrides,
        )

    async def _process_pdf_task(
        self,
        client: LithosClient,
        task_id: str,
        *,
        local_path: Any,
        submitted_by: str,
        title_hint: str | None,
        summary_hint: str | None,
        source_tag: str,
        overrides: InboxOverrides = NO_OVERRIDES,
    ) -> _IngestResult:
        """Validate a ``kind="pdf"`` submission and ingest it (v2 §16).

        Validates ``local_path`` against ``[inbox] pdf_root`` and the file's
        existence **before** acquisition, completing the task terminally (no
        auto-retry) on any failure.  Unlike the URL path, the file is acquired
        (read + hashed + extracted — all local, cheap) before the cache lookup,
        because the synthetic ``source_url`` is only known after hashing and
        the cache-hit replay needs the body anyway (§16.4).
        """
        if not isinstance(local_path, str) or not local_path:
            await self._complete_terminal(
                client,
                task_id,
                outcome="error: invalid submission (kind 'pdf' needs local_path)",
                metric_outcome="invalid_submission",
                inbox_result={"local_path": local_path, "error": "invalid_submission"},
            )
            return None
        if not _valid_source_tag(source_tag):
            await self._complete_terminal(
                client,
                task_id,
                outcome="error: invalid_source_tag",
                metric_outcome="invalid_source_tag",
                inbox_result={"local_path": local_path, "error": "invalid_source_tag"},
            )
            return None
        pdf_root = self.config.inbox.pdf_root
        if not pdf_root:
            await self._complete_terminal(
                client,
                task_id,
                outcome="error: pdf_root_not_configured",
                metric_outcome="pdf_rejected",
                inbox_result={
                    "local_path": local_path,
                    "error": "pdf_root_not_configured",
                },
            )
            return None
        try:
            resolved = resolve_within_root(local_path, Path(pdf_root))
        except ArchivePathError:
            await self._complete_terminal(
                client,
                task_id,
                outcome="error: path_not_in_pdf_root",
                metric_outcome="pdf_rejected",
                inbox_result={
                    "local_path": local_path,
                    "error": "path_not_in_pdf_root",
                },
            )
            return None
        try:
            is_file = resolved.is_file()
            size = resolved.stat().st_size if is_file else 0
        except OSError:
            is_file = False
            size = 0
        if not is_file:
            await self._complete_terminal(
                client,
                task_id,
                outcome=f"file_missing: {local_path}",
                metric_outcome="pdf_rejected",
                inbox_result={"local_path": local_path, "error": "file_missing"},
            )
            return None
        # Bound memory: a local PDF is read whole into memory to hash +
        # extract, so cap it by the same knob the URL fetch uses.
        max_bytes = self.config.storage.max_download_bytes
        if size > max_bytes:
            await self._complete_terminal(
                client,
                task_id,
                outcome=f"error: pdf_too_large ({size} > {max_bytes} bytes)",
                metric_outcome="pdf_rejected",
                inbox_result={"local_path": local_path, "error": "pdf_too_large"},
            )
            return None

        # Read happens in the worker thread; guard the TOCTOU window (the file
        # could vanish/become unreadable between the stat above and the read)
        # so a doomed read completes the task terminally rather than crashing
        # the item and leaving the claim to be re-tried (§5.6 no auto-retry).
        try:
            acquired = await asyncio.to_thread(
                acquire_inbox_pdf,
                resolved,
                config=self.config,
                summary_hint=summary_hint,
            )
        except OSError:
            logger.warning(
                "inbox pdf read failed task_id=%s path=%s",
                task_id,
                local_path,
                exc_info=True,
            )
            await self._complete_terminal(
                client,
                task_id,
                outcome=f"error: file_read_error: {local_path}",
                metric_outcome="pdf_rejected",
                inbox_result={"local_path": local_path, "error": "file_read_error"},
            )
            return None
        return await self._ingest_item(
            client=client,
            source_url=acquired.source_url,
            acquired=acquired,
            submitted_by=submitted_by,
            title_hint=title_hint,
            source_tag=source_tag,
            overrides=overrides,
        )

    async def _ingest_item(
        self,
        *,
        client: LithosClient,
        source_url: str,
        submitted_by: str,
        title_hint: str | None,
        source_tag: str,
        acquire: Callable[[], InboxAcquisition] | None = None,
        acquired: InboxAcquisition | None = None,
        overrides: InboxOverrides = NO_OVERRIDES,
    ) -> _IngestResult:
        """Acquire once, score every enabled profile, fan out, and report.

        The item is identified by *source_url* (used for the cache lookup).
        Acquisition is supplied either pre-computed via *acquired* (the PDF
        path, which must hash the file to know its source_url before the
        lookup) or lazily via the *acquire* thunk (the URL path, run only
        after a cache miss so a full cache-hit skips the network fetch).

        Scores the item against all enabled profiles (in parallel, reusing
        the single acquisition), dispatches a ``RunKind.INBOX`` Run for each
        profile that clears its threshold (sequentially, so the first creates
        the canonical note and the rest merge into it), and aggregates the
        result.

        Returns the per-item outcome used to complete the task, or ``None``
        to signal skip-this-tick — used when *every* clearing profile is busy
        (§5.5 / §10): the task is left un-completed so a later tick retries.
        Returns :class:`_FilterUnavailable` when every candidate profile's
        filter call raised (#292): there is no verdict to complete with, and
        the caller decides between a deferred retry and a terminal error.

        *overrides* (ADR 0002): ``force`` hosts a new item that cleared no
        profile on the top scorer instead of filtering it out; ``tier``
        lowers the tier gates of every dispatch.  Neither applies to an
        existing note, and neither bypasses the #292 deferral.
        """
        started = time.monotonic()
        profiles = self.config.profiles
        scorer = make_default_batch_scorer(self.config)
        if not profiles or scorer is None:
            metrics.inbox_items_processed().add(1, {"outcome": "error"})
            reason = "no_profiles" if not profiles else "no_filter_model"
            return _ItemOutcome(
                outcome=f"error: {reason}",
                cited_nodes=[],
                inbox_result={"source_url": source_url, "error": reason},
                metric_outcome="error",
            )

        # ── Cache-hit replay (§6) ─────────────────────────────────────
        # If this URL is already a note, score + dispatch only the
        # *complement* — profiles that have neither ingested it nor been
        # operator-suppressed (``influx:rejected:<profile>``).  This both
        # avoids re-dispatching profiles already present and re-scores
        # profiles a previous tick left out (e.g. busy-skipped), which is
        # how the §10 try-acquire-skip work is picked up on a later tick.
        cache_note_id = await self._lookup_existing(client, source_url)
        candidate_profiles = profiles
        if cache_note_id is not None:
            candidate_profiles = await self._complement_profiles(
                client, cache_note_id, profiles
            )
            if not candidate_profiles:
                metrics.inbox_items_processed().add(1, {"outcome": "cache_hit"})
                # The URL path skips acquisition on a full cache-hit (archive
                # null); the PDF path pre-acquired (it had to hash the file to
                # know source_url), so report its real archive_path.
                return _ItemOutcome(
                    outcome=(
                        f"cache_hit: existing note {cache_note_id}; "
                        "no new profiles to consider"
                    ),
                    cited_nodes=[cache_note_id],
                    inbox_result={
                        "source_url": source_url,
                        "archive_path": acquired.archive_path if acquired else None,
                        "cache_hit": True,
                        "note_id": cache_note_id,
                        "per_profile": {},
                        "processing_time_ms": int((time.monotonic() - started) * 1000),
                    },
                    metric_outcome="cache_hit",
                )

        # Acquire once (blocking download/extract → thread); bytes + extracted
        # text are reused across every per-profile filter + dispatch below.
        # The PDF path pre-acquires (it hashes the file to derive source_url
        # before the lookup); the URL path acquires lazily here, after the
        # cache miss, so a full cache-hit skips the network fetch entirely.
        if acquired is None:
            if acquire is None:  # exactly one of acquire/acquired is always set
                raise ValueError(
                    "_ingest_item requires exactly one of acquire/acquired"
                )
            acquired = await asyncio.to_thread(acquire)
        candidate = Candidate(
            item_id=f"inbox-{acquired.url_hash}",
            # Title preference (#210): submitter hint → recovered HTML title
            # → bare URL — so the filter scores a real title, not a raw URL.
            # ``.strip()`` mirrors build_inbox_note_item so a whitespace-only
            # hint doesn't win over a real recovered title.
            title=(
                (title_hint or "").strip()
                or acquired.extracted_title
                or acquired.source_url
            ),
            abstract=acquired.summary,
            source_url=acquired.source_url,
        )

        # ── Filter fan-out: score every profile in parallel (§8) ──────
        # Call the batch scorer directly (not Filter.score) so the raw
        # per-profile score is available even below threshold — needed for
        # the per_profile payload (§7.3) and the "top score K" outcome.
        # Trade-off: inbox scoring does not emit the per-decision
        # ``articles_filtered`` metric that Filter.score does (the inbox
        # surfaces outcomes via ``inbox_items_processed`` instead).
        async def _score(profile_cfg: Any) -> _ProfileScore:
            threshold = profile_cfg.thresholds.relevance
            try:
                prompt = await build_filter_prompt(
                    self.config, client, profile=profile_cfg.name
                )
                scores = await scorer([candidate], profile_cfg.name, prompt)
                return _ProfileScore(
                    name=profile_cfg.name,
                    threshold=threshold,
                    scored=scores.get(candidate.item_id),
                    error=False,
                )
            except Exception:  # noqa: BLE001 — per-profile filter isolation (§5.5)
                logger.warning(
                    "inbox filter failed for profile %s",
                    profile_cfg.name,
                    exc_info=True,
                )
                return _ProfileScore(
                    name=profile_cfg.name, threshold=threshold, scored=None, error=True
                )

        # gather preserves config order; profile count is small (§17 leaves a
        # tighter concurrency cap as a future tuning knob).
        scored_profiles = list(
            await asyncio.gather(*(_score(p) for p in candidate_profiles))
        )
        # #292: the §5.5 isolation is only meaningful while *some* profile
        # produced a verdict.  When every filter call raised there is nothing
        # to isolate to — an LLM-slot outage must not masquerade as a
        # below-threshold rejection (which would complete the task for good).
        if all(ps.error for ps in scored_profiles):
            return _FilterUnavailable(
                acquired=acquired,
                scored_profiles=scored_profiles,
                cache_note_id=cache_note_id,
                started=started,
            )
        targets = _select_targets(
            scored_profiles,
            overrides=overrides,
            cache_note_id=cache_note_id,
            candidate=candidate,
            submitted_by=submitted_by,
        )
        if not targets:
            return self._filtered_out_outcome(
                acquired, scored_profiles, cache_note_id, started
            )

        # Overrides never apply to an existing note (ADR 0002): a cache-hit
        # replay dispatches the complement profiles at their own gates, so it
        # cannot rewrite the note with extra enrichment.  The request is still
        # reported below.
        runs = await self._dispatch_all(
            targets,
            acquired=acquired,
            source_tag=source_tag,
            submitted_by=submitted_by,
            title_hint=title_hint,
            overrides=overrides if cache_note_id is None else NO_OVERRIDES,
        )
        dispatched, busy, dispatch_failed = runs.dispatched, runs.busy, runs.failed
        if not dispatched and not dispatch_failed:
            # Every clearing profile was busy — skip this tick and let a later
            # tick retry the whole item (§5.5 / §10); do NOT complete.  This
            # branch never reaches ``_complete``, so log the deferral here so
            # the item is still visible at INFO (it is left ``open`` for a
            # later tick).
            metrics.inbox_items_processed().add(1, {"outcome": "profile_busy_skipped"})
            logger.info(
                "inbox item deferred: all profiles busy source_url=%s profiles=%s",
                _log_source(acquired.source_url),
                busy,
                extra={
                    "source_url": acquired.source_url,
                    "outcome": "profile_busy_skipped",
                    "profiles": list(busy),
                },
            )
            return None

        ingested_names = [
            name for name, (o, _rid) in dispatched.items() if o.ingested > 0
        ]
        # On a cache hit the canonical note id is already known; otherwise
        # take it from the first ingesting dispatch's RunOutcome — the single
        # inbox item merges into one canonical note across profiles, and
        # finding 6 surfaces its id, so no extra cache_lookup_by_url_body.
        note_id = cache_note_id
        if note_id is None:
            for name in ingested_names:
                written = dispatched[name][0].written_note_ids
                if written:
                    note_id = written[0]
                    break

        forced_target = next((t for t in targets if t.forced), None)
        per_profile = self._build_per_profile(
            scored_profiles, dispatched, busy, dispatch_failed, note_id, forced_target
        )
        filter_errors = [ps.name for ps in scored_profiles if ps.error]
        outcome_str = self._build_outcome_string(
            ingested_names,
            dispatched,
            busy,
            dispatch_failed,
            filter_errors,
            cache_note_id,
        )
        override_suffix, override = _override_report(
            overrides, forced_target, runs.built_tags, ingested_names
        )
        outcome_str += override_suffix
        if cache_note_id is not None:
            metric_outcome = "cache_hit"
        else:
            metric_outcome = "ingested" if ingested_names else "error"
        metrics.inbox_items_processed().add(1, {"outcome": metric_outcome})

        inbox_result: dict[str, Any] = {
            "source_url": acquired.source_url,
            "archive_path": acquired.archive_path,
            "cache_hit": cache_note_id is not None,
            "per_profile": per_profile,
            "processing_time_ms": int((time.monotonic() - started) * 1000),
        }
        if override is not None:
            inbox_result["override"] = override
        return _ItemOutcome(
            outcome=outcome_str,
            cited_nodes=[note_id] if note_id else [],
            inbox_result=inbox_result,
            metric_outcome=metric_outcome,
            ingested_profiles=tuple(ingested_names),
        )

    async def _dispatch_all(
        self,
        targets: list[_DispatchTarget],
        *,
        acquired: InboxAcquisition,
        source_tag: str,
        submitted_by: str,
        title_hint: str | None,
        overrides: InboxOverrides,
    ) -> _Dispatches:
        """Dispatch each target in turn, isolating busy / failed profiles.

        Sequential so the first write creates the canonical note and the
        rest merge into it.
        """
        runs = _Dispatches()
        for target in targets:
            name = target.name
            run_id = uuid.uuid4().hex
            try:
                async with self.coordinator.hold(name):
                    outcome = await dispatch_profile(
                        name,
                        scored=target.scored,
                        acquired=acquired,
                        source_tag=source_tag,
                        submitted_by=submitted_by,
                        title_hint=title_hint,
                        config=self.config,
                        probe_loop=self.probe_loop,
                        ledger=self.ledger,
                        run_id=run_id,
                        thresholds=self._dispatch_thresholds(target, overrides),
                        forced=target.forced,
                        on_built=(
                            partial(_record_tags, runs.built_tags, name)
                            if overrides.requested
                            else None
                        ),
                    )
                runs.dispatched[name] = (outcome, run_id)
            except ProfileBusyError:
                runs.busy.append(name)
                logger.info("inbox profile %s busy; skipping this tick", name)
            except Exception:  # noqa: BLE001 — per-profile dispatch isolation (§5.5)
                # A dispatch failure for one profile must not abandon the item:
                # the lock is already released, sibling profiles still run, and
                # the item completes with a partial outcome.  Abandoning here
                # would orphan an earlier profile's write and double its ledger
                # entry on the retry.
                logger.warning(
                    "inbox dispatch failed for profile %s", name, exc_info=True
                )
                runs.failed[name] = "dispatch_error"
        return runs

    def _dispatch_thresholds(
        self, target: _DispatchTarget, overrides: InboxOverrides
    ) -> ProfileThresholds | None:
        """Override tier gates for *target*, or ``None`` for the profile's own."""
        if not overrides.requested:
            return None
        base = next(
            (p.thresholds for p in self.config.profiles if p.name == target.name),
            ProfileThresholds(),
        )
        return effective_thresholds(
            base, target.scored.score, forced=target.forced, tier=overrides.tier
        )

    def _filtered_out_outcome(
        self,
        acquired: InboxAcquisition,
        scored_profiles: list[_ProfileScore],
        cache_note_id: str | None,
        started: float,
    ) -> _ItemOutcome:
        """Build the terminal outcome when no candidate profile cleared (§7.1).

        Frames as a cache-hit replay (``no new profiles matched``) when this
        URL is already a note, else a fresh ``filtered out: top score …``.
        Profiles whose filter call raised are appended (``; a, b filter
        failed``, #292) so a verdict reached with some profiles missing is
        auditable — the all-failed case never gets here (it is deferred).
        """
        if cache_note_id is not None:
            metric_outcome = "cache_hit"
            metrics.inbox_items_processed().add(1, {"outcome": metric_outcome})
            outcome = (
                f"cache_hit: existing note {cache_note_id}; no new profiles matched"
            )
        else:
            metric_outcome = "filtered_out"
            metrics.inbox_items_processed().add(1, {"outcome": metric_outcome})
            # (score, name, threshold) for every profile the model scored.
            scored = [
                (ps.scored.score, ps.name, ps.threshold)
                for ps in scored_profiles
                if ps.scored is not None
            ]
            if scored:
                top_score, top_name, top_threshold = max(scored)
                outcome = (
                    f"filtered out: top score {top_score} ({top_name}) "
                    f"below threshold {top_threshold}"
                )
            else:
                outcome = "filtered out: no profile scored the item"
        filter_errors = [ps.name for ps in scored_profiles if ps.error]
        if filter_errors:
            outcome += f"; {', '.join(filter_errors)} filter failed"
        return _ItemOutcome(
            outcome=outcome,
            cited_nodes=[cache_note_id] if cache_note_id else [],
            inbox_result={
                "source_url": acquired.source_url,
                "archive_path": acquired.archive_path,
                "cache_hit": cache_note_id is not None,
                "per_profile": self._build_per_profile(
                    scored_profiles, {}, [], {}, None
                ),
                "processing_time_ms": int((time.monotonic() - started) * 1000),
            },
            metric_outcome=metric_outcome,
        )

    async def _resolve_filter_unavailable(
        self,
        client: LithosClient,
        task_id: str,
        metadata: dict[str, Any],
        signal: _FilterUnavailable,
    ) -> None:
        """Defer or terminally fail an item no profile could score (#292).

        Counts this attempt on top of the ``inbox_retry`` block the task
        already carries.  Within ``[inbox] filter_unavailable_max_retries``
        the task is left ``open`` with its backoff recorded
        (:meth:`_defer_filter_unavailable`); past the budget it completes
        with an explicit ``error: filter_unavailable`` — never
        ``filtered_out`` — so the submitter can tell "unscored" from
        "rejected" and resubmit (:meth:`_abandon_filter_unavailable`).
        """
        attempts = _retry_attempts(metadata) + 1
        if attempts > self.config.inbox.filter_unavailable_max_retries:
            await self._abandon_filter_unavailable(client, task_id, signal, attempts)
        else:
            await self._defer_filter_unavailable(client, task_id, signal, attempts)

    async def _abandon_filter_unavailable(
        self,
        client: LithosClient,
        task_id: str,
        signal: _FilterUnavailable,
        attempts: int,
    ) -> None:
        """Complete an item whose filter-unavailable retry budget is spent."""
        failed = [ps.name for ps in signal.scored_profiles]
        logger.warning(
            "inbox item abandoned: filter unavailable for every profile on "
            "%d attempt(s) source_url=%s profiles=%s task_id=%s",
            attempts,
            _log_source(signal.acquired.source_url),
            failed,
            task_id,
        )
        metrics.inbox_items_processed().add(
            1, {"outcome": _RETRY_REASON_FILTER_UNAVAILABLE}
        )
        await self._complete(
            client,
            task_id,
            _ItemOutcome(
                outcome=(
                    f"error: filter_unavailable after {attempts} attempt(s) "
                    f"({', '.join(failed)} filter failed)"
                ),
                cited_nodes=[signal.cache_note_id] if signal.cache_note_id else [],
                inbox_result={
                    "source_url": signal.acquired.source_url,
                    "archive_path": signal.acquired.archive_path,
                    "cache_hit": signal.cache_note_id is not None,
                    "error": _RETRY_REASON_FILTER_UNAVAILABLE,
                    "attempts": attempts,
                    "per_profile": self._build_per_profile(
                        signal.scored_profiles, {}, [], {}, None
                    ),
                    "processing_time_ms": int(
                        (time.monotonic() - signal.started) * 1000
                    ),
                },
                metric_outcome=_RETRY_REASON_FILTER_UNAVAILABLE,
            ),
        )

    async def _defer_filter_unavailable(
        self,
        client: LithosClient,
        task_id: str,
        signal: _FilterUnavailable,
        attempts: int,
    ) -> None:
        """Leave an unscorable item ``open`` with its retry backoff recorded.

        Writes the ``inbox_retry`` block (attempt count + ``not_before``)
        and releases the ``ingest`` claim; the tick skips the task until the
        stamp passes.  Both Lithos calls are best-effort: a lost update just
        means a retry next tick without backoff, a lost release leaves the
        lease to expire.
        """
        cfg = self.config.inbox
        failed = [ps.name for ps in signal.scored_profiles]
        now = datetime.now(UTC)
        not_before = now + timedelta(
            minutes=_backoff_minutes(
                attempts,
                base=cfg.filter_unavailable_backoff_minutes,
                cap=cfg.filter_unavailable_backoff_max_minutes,
            )
        )
        deferred_outcome = f"{_RETRY_REASON_FILTER_UNAVAILABLE}_deferred"
        metrics.inbox_items_processed().add(1, {"outcome": deferred_outcome})
        logger.warning(
            "inbox item deferred: filter unavailable for every profile "
            "source_url=%s attempt=%d/%d retry_after=%s profiles=%s task_id=%s",
            _log_source(signal.acquired.source_url),
            attempts,
            cfg.filter_unavailable_max_retries + 1,
            not_before.isoformat(),
            failed,
            task_id,
            extra={
                "source_url": signal.acquired.source_url,
                "outcome": deferred_outcome,
                "profiles": failed,
                "task_id": task_id,
                "attempt": attempts,
                "not_before": not_before.isoformat(),
            },
        )
        try:
            await client.task_update_body(
                task_id=task_id,
                agent=cfg.agent_id,
                metadata={
                    _RETRY_METADATA_KEY: {
                        "reason": _RETRY_REASON_FILTER_UNAVAILABLE,
                        "attempts": attempts,
                        "last_attempt_at": now.isoformat(),
                        "not_before": not_before.isoformat(),
                    }
                },
            )
        except (LithosError, LCMAError):
            logger.warning(
                "inbox task_update failed task_id=%s; retry backoff not recorded",
                task_id,
                exc_info=True,
            )
            metrics.inbox_task_call_failures().add(1, {"phase": "update"})
        try:
            await client.task_release_body(
                task_id=task_id, agent=cfg.agent_id, aspect=_CLAIM_ASPECT
            )
        except (LithosError, LCMAError):
            logger.warning(
                "inbox task_release failed task_id=%s", task_id, exc_info=True
            )
            metrics.inbox_task_call_failures().add(1, {"phase": "release"})

    async def _lookup_existing(
        self, client: LithosClient, source_url: str
    ) -> str | None:
        """Return the existing canonical note id for *source_url*, or ``None``.

        Best-effort: a lookup failure is treated as a miss so the cache-hit
        replay (§6) is purely an optimisation, never a correctness gate.
        """
        try:
            body = await client.cache_lookup_by_url_body(source_url=source_url)
        except (LithosError, LCMAError) as exc:
            # Graceful degradation, not a failure — no stack trace (this fires
            # once per item during a Lithos blip; the error class + message is
            # enough to correlate without spamming traces).
            logger.warning(
                "inbox cache lookup failed for %s; treating as miss: %s",
                source_url,
                exc,
            )
            return None
        return _extract_note_id(body)

    async def _complement_profiles(
        self, client: LithosClient, note_id: str, profiles: list[Any]
    ) -> list[Any]:
        """Profiles eligible for cache-hit replay (§6): enabled minus those
        that already ingested the note minus operator-suppressed
        (``influx:rejected:<profile>``).

        Best-effort: on read OR parse failure, fall back to replaying all
        profiles (the in-Run ``write_note`` merge dedupes already-present
        entries idempotently).  Cache-hit replay is an optimisation, never a
        correctness gate — a malformed / non-Influx note sharing the URL must
        not poison the item (which would crash every retry forever).
        """
        try:
            note = await client.read_note(note_id=note_id)
            parsed = parse_note(str(note.get("content") or ""))
            ingested = {e.profile_name for e in parse_profile_relevance(parsed)}
        except (LithosError, LCMAError) as exc:
            # Replay-all fallback is correct-by-design (merge dedupes), so this
            # is a degradation, not a failure — message + identifier, no trace.
            logger.warning(
                "inbox read_note failed for %s; replaying all profiles: %s",
                note_id,
                exc,
            )
            return profiles
        except Exception as exc:  # noqa: BLE001 — parse of a non-canonical note must not poison
            logger.warning(
                "inbox could not parse existing note %s; replaying all profiles: %s",
                note_id,
                exc,
            )
            return profiles
        tags = note.get("tags") or []
        suppressed = {
            tag[len(_REJECTED_TAG_PREFIX) :]
            for tag in tags
            if isinstance(tag, str) and tag.startswith(_REJECTED_TAG_PREFIX)
        }
        excluded = ingested | suppressed
        return [p for p in profiles if p.name not in excluded]

    @staticmethod
    def _build_per_profile(
        scored_profiles: list[_ProfileScore],
        dispatched: dict[str, tuple[RunOutcome, str]],
        busy: list[str],
        dispatch_failed: dict[str, str],
        note_id: str | None,
        forced_target: _DispatchTarget | None = None,
    ) -> dict[str, Any]:
        """Assemble the structured ``per_profile`` payload (§7.3).

        A forced host's entry is marked ``"forced": true`` and carries the
        score it was dispatched at (0 when no profile scored the item).
        """
        per_profile: dict[str, Any] = {}
        for ps in scored_profiles:
            forced = forced_target is not None and ps.name == forced_target.name
            # score is present for every dispatched / busy / failed profile
            # (drawn from the clearing profiles, which have a non-None score,
            # or the forced host, whose dispatched score is used).
            if forced and forced_target is not None:
                score: int | None = forced_target.scored.score
            else:
                score = ps.scored.score if ps.scored is not None else None
            if ps.name in dispatched:
                outcome, run_id = dispatched[ps.name]
                ingested = outcome.ingested > 0
                entry: dict[str, Any] = {
                    "score": score,
                    "ingested": ingested,
                    "run_id": run_id,
                }
                if ingested:
                    entry["note_id"] = note_id
                else:
                    entry["reason"] = (
                        outcome.skip_reason or outcome.error or "not_ingested"
                    )
                if forced:
                    entry["forced"] = True
                per_profile[ps.name] = entry
            elif ps.name in dispatch_failed:
                per_profile[ps.name] = {
                    "score": score,
                    "ingested": False,
                    "reason": dispatch_failed[ps.name],
                }
                if forced:
                    per_profile[ps.name]["forced"] = True
            elif ps.name in busy:
                per_profile[ps.name] = {
                    "score": score,
                    "ingested": False,
                    "reason": "profile_busy",
                }
            elif ps.error:
                per_profile[ps.name] = {"ingested": False, "reason": "filter_error"}
            elif ps.scored is None:
                per_profile[ps.name] = {"ingested": False, "reason": "not_scored"}
            else:
                per_profile[ps.name] = {
                    "score": score,
                    "ingested": False,
                    "reason": "below_threshold",
                }
        return per_profile

    @staticmethod
    def _build_outcome_string(
        ingested_names: list[str],
        dispatched: dict[str, tuple[RunOutcome, str]],
        busy: list[str],
        dispatch_failed: dict[str, str],
        filter_errors: list[str],
        cache_note_id: str | None = None,
    ) -> str:
        """Build the free-text outcome string (§7.1).

        ``total`` counts profiles that were ingestion candidates or failed
        being made into one — cleared-and-dispatched, busy, dispatch-failed,
        and filter-errored.  Profiles that scored below threshold are not
        candidates and are excluded (they surface only in ``per_profile``).
        Filter failures (§5.5 / #196) are reported as ``X filter failed``.
        When *cache_note_id* is set the item is a cache-hit replay (§6) and
        the wording shifts to ``cache_hit: … added N profile entr…``.
        """
        total = len(dispatched) + len(busy) + len(dispatch_failed) + len(filter_errors)
        failed = [
            (name, (o.skip_reason or o.error or "no note written"))
            for name, (o, _rid) in dispatched.items()
            if o.ingested == 0
        ]
        failed += list(dispatch_failed.items())

        issues: list[str] = []
        if busy:
            issues.append(f"{', '.join(busy)} profile_busy")
        for name, reason in failed:
            issues.append(f"{name} failed: {reason}")
        if filter_errors:
            issues.append(f"{', '.join(filter_errors)} filter failed")

        tail = ("; " + "; ".join(issues)) if issues else ""
        names = ", ".join(ingested_names)

        if cache_note_id is not None:
            prefix = f"cache_hit: existing note {cache_note_id}; "
            if not ingested_names:
                return prefix + f"no new profiles matched{tail}"
            entry_word = "entry" if len(ingested_names) == 1 else "entries"
            return (
                prefix
                + f"added {len(ingested_names)} profile {entry_word}: {names}{tail}"
            )

        if not ingested_names:
            return f"not ingested ({'; '.join(issues) or 'no note written'})"
        if not issues and len(ingested_names) == total:
            return f"ingested into {len(ingested_names)} profile(s): {names}"
        return f"ingested into {len(ingested_names)}/{total} profiles ({names}){tail}"

    async def _complete(
        self, client: LithosClient, task_id: str, result: _ItemOutcome
    ) -> None:
        """Attach the structured ``inbox_result`` then complete the task.

        ``task_update`` failures are non-fatal: the structured payload is a
        convenience, the completion + outcome string is the contract.
        """
        agent = self.config.inbox.agent_id
        try:
            await client.task_update_body(
                task_id=task_id,
                agent=agent,
                metadata={"inbox_result": result.inbox_result},
            )
        except (LithosError, LCMAError):
            logger.warning(
                "inbox task_update failed task_id=%s; completing anyway",
                task_id,
                exc_info=True,
            )
            metrics.inbox_task_call_failures().add(1, {"phase": "update"})
        try:
            await client.task_complete_body(
                task_id=task_id,
                agent=agent,
                outcome=result.outcome,
                cited_nodes=result.cited_nodes or None,
            )
        except (LithosError, LCMAError):
            logger.warning(
                "inbox task_complete failed task_id=%s", task_id, exc_info=True
            )
            metrics.inbox_task_call_failures().add(1, {"phase": "complete"})
            return

        # Single per-item operational summary: the happy-path INFO line an
        # operator greps to see exactly which URL / local PDF was processed and
        # how it resolved.  Emitted once per completed item (success, filtered,
        # cache-hit, and validation-terminal all funnel through here); the
        # busy-skip path logs its own deferral line instead.
        ir = result.inbox_result
        source = ir.get("source_url") or ir.get("local_path") or "<unknown>"
        logger.info(
            "inbox item done source_url=%s outcome=%s profiles=%s task_id=%s",
            _log_source(source),
            result.metric_outcome,
            list(result.ingested_profiles),
            task_id,
            extra={
                "source_url": source,
                "outcome": result.metric_outcome,
                "profiles": list(result.ingested_profiles),
                "task_id": task_id,
            },
        )

    async def _complete_terminal(
        self,
        client: LithosClient,
        task_id: str,
        *,
        outcome: str,
        metric_outcome: str,
        inbox_result: dict[str, Any],
    ) -> None:
        """Record a validation-terminal outcome (#212) then complete the task.

        Centralises the ``inbox_items_processed`` increment for the no-retry
        validation failures (invalid submission / source_tag / pdf rejection)
        that otherwise never reached metrics.  These are pre-flight rejections
        (before acquisition/scoring), so the ``inbox_result`` payload
        intentionally omits ``processing_time_ms`` — consumers should treat it
        as optional and read it with ``.get``.
        """
        metrics.inbox_items_processed().add(1, {"outcome": metric_outcome})
        await self._complete(
            client,
            task_id,
            _ItemOutcome(
                outcome=outcome,
                cited_nodes=[],
                inbox_result=inbox_result,
                metric_outcome=metric_outcome,
            ),
        )
