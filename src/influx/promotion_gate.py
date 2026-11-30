"""Promotion gate evaluating recent run health (issue #165).

Builds on the :func:`influx.run_assessment.classify_degradation_severity`
split from #164 to produce a single pass/fail signal a promotion
script can consume:

* **Hard fail** on any ``unexpected_failure`` run in the recent
  window — write-time data integrity, scorer execution failures,
  fetch / ingestion stall ratchets, etc.  These are always actionable
  regressions.
* **Tolerate** ``filter_stall`` (#326).  The ledger still grades it
  ``unexpected_failure``, but a narrow profile rejecting every candidate
  on a day its sources publish little is the filter working as
  configured, so the gate counts such runs in a bucket of their own:
  not a hard fail, and not part of the lossy ratio.  A run that stalled
  *and* carries another reason is graded on that other reason.
* **Soft fail** when the ratio of ``expected_lossy`` runs in the
  window exceeds a configured threshold — tolerated upstream noise
  is fine in small doses but becomes a quality signal if it
  dominates.
* **Pass** otherwise, with a human-readable summary listing the
  severity breakdown and the top driver reasons / domains so the
  operator sees *why* the gate landed where it did even on success.

Pure module — no IO, no Lithos client.  The CLI subcommand in
``scripts/influx-diagnose.py`` reads ``runs.jsonl`` and passes the
entries in; tests pass synthetic entries directly.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from influx.run_assessment import (
    KNOWN_DEGRADED_REASONS,
    classify_degradation_severity,
)

__all__ = [
    "PromotionGateConfig",
    "PromotionGateResult",
    "evaluate_promotion_gate",
    "format_gate_summary",
]

_LEDGER_SEVERITIES = ("success", "expected_lossy", "unexpected_failure")
_FILTER_STALL = "filter_stall"


@dataclass(frozen=True, slots=True)
class PromotionGateConfig:
    """Tunables for :func:`evaluate_promotion_gate`.

    Attributes
    ----------
    window_runs:
        Maximum number of recent scheduled completed runs to
        evaluate.  Runs older than this are ignored.  Defaults to
        20 — a roughly-day-long window at the typical hourly cadence.
    max_expected_lossy_ratio:
        Hard ceiling on the ratio of ``expected_lossy`` runs in the
        window.  The gate fails with reason
        ``"expected_lossy_above_threshold"`` when the observed ratio
        is **strictly greater than** this value; a ratio exactly
        equal to the threshold passes (so an operator setting ``0.5``
        does not see the gate flap on a clean 50/50 split).  Defaults
        to 0.5 (half the window).  Set to 1.0 to disable the ratio
        check entirely (no observable ratio can exceed 1.0).
    min_runs_required:
        Refuse to evaluate when fewer than this many scheduled
        completed runs are present in the window.  Prevents
        spurious pass / fail on a freshly-started deployment.
        Defaults to 5.
    """

    window_runs: int = 20
    max_expected_lossy_ratio: float = 0.5
    min_runs_required: int = 5

    def __post_init__(self) -> None:
        """Validate config values at construction time (Copilot review on PR #172).

        Reject obviously-bogus values up front so a CI misconfiguration
        (e.g. ``min_runs_required = 0`` making the insufficient-runs
        check unreachable, or a negative ratio that no real run can
        satisfy) cannot silently promote.  Raised as ``ValueError`` so
        the operator sees the specific bad knob rather than a vague
        downstream failure.
        """
        if self.window_runs < 1:
            raise ValueError(f"window_runs must be >= 1, got {self.window_runs}")
        if self.min_runs_required < 1:
            raise ValueError(
                f"min_runs_required must be >= 1, got {self.min_runs_required}"
            )
        if not 0.0 <= self.max_expected_lossy_ratio <= 1.0:
            raise ValueError(
                "max_expected_lossy_ratio must be in [0.0, 1.0], got "
                f"{self.max_expected_lossy_ratio}"
            )


@dataclass(frozen=True, slots=True)
class PromotionGateResult:
    """Outcome of :func:`evaluate_promotion_gate`.

    Attributes
    ----------
    passed:
        Overall verdict — ``True`` only when no unexpected failures
        landed in the window AND the expected-lossy ratio is at or
        below the configured threshold.
    reason:
        Stable machine-readable code: ``"ok"``,
        ``"insufficient_runs"``, ``"unexpected_failure_present"``,
        ``"expected_lossy_above_threshold"``.  Callers can branch
        on this without parsing the human-readable summary.
    runs_evaluated:
        How many scheduled completed runs the gate actually
        inspected (clamped to ``config.window_runs``).
    severity_counts:
        ``{"success": N, "expected_lossy": N, "filter_stall": N,
        "unexpected_failure": N}`` — exhaustive bucket counts for the
        inspected runs, as the gate grades them.  ``filter_stall`` holds
        the runs whose only reason is ``filter_stall`` (tolerated, #326);
        the ledger records those as ``unexpected_failure``.
    expected_lossy_ratio:
        ``expected_lossy_count / runs_evaluated`` — ``0.0`` when
        ``runs_evaluated == 0``.
    unexpected_failure_runs:
        The actual ledger entries that triggered the hard fail (or
        empty when ``"unexpected_failure" not in reason``).  Surfaced
        so the operator can drill into the offending run_ids without
        a second ledger fetch.
    top_drivers:
        ``{"reasons": {reason: count}, "profiles": {profile: count},
        "filter_stall_profiles": {profile: count}}`` breakdown across
        all evaluated runs.  Helps the operator spot whether a single
        profile / a single reason dominates, and which profiles the
        tolerated ``filter_stall`` runs came from.
    """

    passed: bool
    reason: str
    runs_evaluated: int
    severity_counts: dict[str, int]
    expected_lossy_ratio: float
    unexpected_failure_runs: list[dict[str, Any]] = field(default_factory=list)
    top_drivers: dict[str, dict[str, int]] = field(default_factory=dict)


def _string_reasons(entry: dict[str, Any]) -> list[str]:
    """Return the entry's degraded reasons, dropping any non-string value."""
    return [r for r in entry.get("degraded_reasons") or [] if isinstance(r, str)]


def _ranked(counts: dict[str, int], limit: int | None = None) -> str:
    """Render ``name=count`` pairs, highest count first, then by name."""
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return " ".join(f"{name}={count}" for name, count in ranked[:limit])


def _gate_bucket(entry: dict[str, Any]) -> str:
    """Grade one ledger entry the way the gate counts it.

    Prefers the persisted ``degradation_severity`` (issue #164) and
    recomputes from the reason list for entries written before it.
    A ``filter_stall`` is then set aside (#326): the run is graded on
    its remaining reasons, and lands in the ``filter_stall`` bucket
    when there are none.  The stall is not set aside beside a reason
    this gate does not know: a newer ledger writer may have graded the
    run ``unexpected_failure`` for it, so that verdict stands.
    """
    reasons = _string_reasons(entry)
    severity = entry.get("degradation_severity")
    if severity not in _LEDGER_SEVERITIES:
        severity = classify_degradation_severity(reasons)
    if severity != "unexpected_failure" or _FILTER_STALL not in reasons:
        return str(severity)
    others = set(reasons) - {_FILTER_STALL}
    if others - KNOWN_DEGRADED_REASONS:
        return "unexpected_failure"
    remaining = classify_degradation_severity(sorted(others))
    return _FILTER_STALL if remaining == "success" else remaining


def evaluate_promotion_gate(
    entries: list[dict[str, Any]],
    config: PromotionGateConfig | None = None,
) -> PromotionGateResult:
    """Evaluate the promotion gate against *entries* (newest first).

    *entries* is the raw shape returned by
    :meth:`influx.run_ledger.RunLedger.recent` — the gate filters
    to ``status=="completed"`` AND ``kind=="scheduled"`` runs only
    (skipped / failed / manual / backfill runs are excluded because
    their semantics don't fit the steady-state quality signal we are
    gating on).

    Pure function — order-sensitive on the inspected window (the
    "recent" semantics come from the caller passing entries
    newest-first), otherwise stateless.
    """
    cfg = config if config is not None else PromotionGateConfig()
    severity_counts = {
        "success": 0,
        "expected_lossy": 0,
        _FILTER_STALL: 0,
        "unexpected_failure": 0,
    }
    inspected: list[dict[str, Any]] = []
    unexpected: list[dict[str, Any]] = []
    reason_counts: dict[str, int] = {}
    profile_counts: dict[str, int] = {}
    stalled_profile_counts: dict[str, int] = {}

    for entry in entries:
        if len(inspected) >= cfg.window_runs:
            break
        if entry.get("status") != "completed":
            continue
        if entry.get("kind") != "scheduled":
            continue
        inspected.append(entry)
        severity = _gate_bucket(entry)
        severity_counts[severity] += 1
        if severity == "unexpected_failure":
            unexpected.append(entry)
        profile = entry.get("profile")
        reasons = _string_reasons(entry)
        if isinstance(profile, str) and profile:
            profile_counts[profile] = profile_counts.get(profile, 0) + 1
            if _FILTER_STALL in reasons:
                stalled_profile_counts[profile] = (
                    stalled_profile_counts.get(profile, 0) + 1
                )
        for reason in reasons:
            reason_counts[reason] = reason_counts.get(reason, 0) + 1

    runs_evaluated = len(inspected)
    expected_lossy_ratio = (
        severity_counts["expected_lossy"] / runs_evaluated
        if runs_evaluated > 0
        else 0.0
    )
    top_drivers = {
        "reasons": reason_counts,
        "profiles": profile_counts,
        "filter_stall_profiles": stalled_profile_counts,
    }

    if runs_evaluated < cfg.min_runs_required:
        return PromotionGateResult(
            passed=False,
            reason="insufficient_runs",
            runs_evaluated=runs_evaluated,
            severity_counts=severity_counts,
            expected_lossy_ratio=expected_lossy_ratio,
            top_drivers=top_drivers,
        )

    if unexpected:
        return PromotionGateResult(
            passed=False,
            reason="unexpected_failure_present",
            runs_evaluated=runs_evaluated,
            severity_counts=severity_counts,
            expected_lossy_ratio=expected_lossy_ratio,
            unexpected_failure_runs=unexpected,
            top_drivers=top_drivers,
        )

    if expected_lossy_ratio > cfg.max_expected_lossy_ratio:
        return PromotionGateResult(
            passed=False,
            reason="expected_lossy_above_threshold",
            runs_evaluated=runs_evaluated,
            severity_counts=severity_counts,
            expected_lossy_ratio=expected_lossy_ratio,
            top_drivers=top_drivers,
        )

    return PromotionGateResult(
        passed=True,
        reason="ok",
        runs_evaluated=runs_evaluated,
        severity_counts=severity_counts,
        expected_lossy_ratio=expected_lossy_ratio,
        top_drivers=top_drivers,
    )


def format_gate_summary(
    result: PromotionGateResult,
    config: PromotionGateConfig | None = None,
) -> str:
    """Render a human-readable promotion-gate summary.

    Stable, line-oriented so operators can ``grep`` / ``less``.
    Includes the verdict, the severity counts, the expected-lossy
    ratio (relative to the configured threshold), the top driver
    reasons / profiles, every profile with a ``filter_stall`` run, and
    — on a hard fail — the specific failing run_ids so the operator has
    a direct drill-in target.
    """
    cfg = config if config is not None else PromotionGateConfig()
    verdict = "PASS" if result.passed else "FAIL"
    lines: list[str] = []
    lines.append(f"Promotion gate: {verdict}")
    lines.append(f"  reason          : {result.reason}")
    lines.append(
        f"  runs_evaluated  : {result.runs_evaluated} "
        f"(window={cfg.window_runs}, min_required={cfg.min_runs_required})"
    )
    counts = result.severity_counts
    lines.append(
        "  severity_counts : "
        f"success={counts.get('success', 0)} "
        f"expected_lossy={counts.get('expected_lossy', 0)} "
        f"filter_stall={counts.get(_FILTER_STALL, 0)} "
        f"unexpected_failure={counts.get('unexpected_failure', 0)}"
    )
    lines.append(
        "  expected_lossy  : "
        f"ratio={result.expected_lossy_ratio:.2f} "
        f"(max={cfg.max_expected_lossy_ratio:.2f})"
    )

    reasons = result.top_drivers.get("reasons") or {}
    if reasons:
        lines.append(f"  top reasons     : {_ranked(reasons, limit=5)}")

    profiles = result.top_drivers.get("profiles") or {}
    if profiles:
        lines.append(f"  profiles        : {_ranked(profiles, limit=5)}")

    stalled = result.top_drivers.get("filter_stall_profiles") or {}
    if stalled:
        lines.append(f"  stalled profiles: {_ranked(stalled)}")

    if result.unexpected_failure_runs:
        lines.append("")
        lines.append("Unexpected-failure runs (most recent first):")
        for entry in result.unexpected_failure_runs:
            run_id = entry.get("run_id", "?")
            profile = entry.get("profile", "?")
            reasons_list = entry.get("degraded_reasons") or []
            reasons_str = ",".join(str(r) for r in reasons_list) or "<none>"
            lines.append(f"  run_id={run_id} profile={profile} reasons={reasons_str}")

    # No trailing newline — caller decides how to emit (Copilot review
    # on PR #172: wrapping in ``print(...)`` previously added a second
    # newline and produced extra blank lines in CI logs).
    return "\n".join(lines)
