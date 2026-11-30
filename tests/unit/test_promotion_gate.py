"""Unit tests for the promotion gate (issue #165).

The gate consumes ledger-shaped entries and produces a pass/fail
verdict for a staging-promotion script.  Tests pin:

* Filtering: only ``status="completed"`` AND ``kind="scheduled"``
  runs count.
* The three failure modes — ``insufficient_runs``,
  ``unexpected_failure_present``, ``expected_lossy_above_threshold``.
* The success mode (``"ok"``) and that the ratio comparison is
  strict ``>`` rather than ``>=`` — a ratio exactly equal to the
  configured max passes; only ratios strictly above it fail.
* The top-driver / unexpected-failure summary surfaces.
* Backward-compat: entries written before #164 land in the ledger
  without ``degradation_severity``; the gate falls back to
  recomputing from ``degraded_reasons``.
"""

from __future__ import annotations

from typing import Any

import pytest

from influx.promotion_gate import (
    PromotionGateConfig,
    evaluate_promotion_gate,
    format_gate_summary,
)

# ── Config validation (Copilot review on PR #172) ─────────────────────


class TestPromotionGateConfigValidation:
    """``PromotionGateConfig.__post_init__`` rejects bogus knob values.

    Without validation, a CI misconfiguration like ``min_runs_required=0``
    silently makes the insufficient-runs check unreachable and the gate
    can pass on an empty window.  Pinning the contract here keeps the
    knobs from drifting back into the wild west.
    """

    def test_window_runs_below_one_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="window_runs"):
            PromotionGateConfig(window_runs=0)
        with pytest.raises(ValueError, match="window_runs"):
            PromotionGateConfig(window_runs=-1)

    def test_min_runs_required_below_one_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="min_runs_required"):
            PromotionGateConfig(min_runs_required=0)
        with pytest.raises(ValueError, match="min_runs_required"):
            PromotionGateConfig(min_runs_required=-1)

    def test_max_expected_lossy_ratio_out_of_range_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="max_expected_lossy_ratio"):
            PromotionGateConfig(max_expected_lossy_ratio=-0.01)
        with pytest.raises(ValueError, match="max_expected_lossy_ratio"):
            PromotionGateConfig(max_expected_lossy_ratio=1.01)

    def test_ratio_at_zero_and_one_are_accepted(self) -> None:
        # 0.0 = "any expected_lossy fails" — a tightening operator may
        # want this.  1.0 = "no observable ratio can exceed 1.0", so
        # the lossy-ratio check is effectively disabled.
        PromotionGateConfig(max_expected_lossy_ratio=0.0)
        PromotionGateConfig(max_expected_lossy_ratio=1.0)


# ── Formatter contract: no trailing newline ───────────────────────────


class TestFormatGateSummaryNewlines:
    """``format_gate_summary`` returns text WITHOUT a trailing newline.

    Caller decides how to emit (default ``print(...)`` adds the single
    final newline).  Copilot review on PR #172: a function-side
    trailing newline plus ``print`` produced extra blank lines in CI
    logs.
    """

    def test_no_trailing_newline(self) -> None:
        entries = [
            {
                "run_id": "r-1",
                "profile": "alpha",
                "kind": "scheduled",
                "status": "completed",
                "degraded_reasons": [],
                "degradation_severity": "success",
            }
        ]
        result = evaluate_promotion_gate(
            entries, PromotionGateConfig(min_runs_required=1)
        )
        text = format_gate_summary(result, PromotionGateConfig(min_runs_required=1))
        assert not text.endswith("\n"), (
            "format_gate_summary must not return a trailing newline; the "
            "caller decides how to emit"
        )
        # Still ends with the substantive last line.
        assert text.endswith("success=1 expected_lossy=0 unexpected_failure=0") or (
            "success=1" in text
        )


def _entry(
    *,
    run_id: str,
    severity: str | None = "success",
    reasons: list[str] | None = None,
    profile: str = "alpha",
    kind: str = "scheduled",
    status: str = "completed",
) -> dict[str, Any]:
    """Build a ledger-shaped entry suitable for the gate."""
    entry: dict[str, Any] = {
        "run_id": run_id,
        "profile": profile,
        "kind": kind,
        "status": status,
        "degraded_reasons": list(reasons or []),
    }
    # ``severity=None`` means "simulate a legacy entry written before
    # issue #164 landed" — the gate must fall back to recomputing.
    if severity is not None:
        entry["degradation_severity"] = severity
    return entry


# ── Filtering ─────────────────────────────────────────────────────────


class TestEntryFiltering:
    """The gate only inspects scheduled completed runs."""

    def test_skipped_and_failed_entries_are_ignored(self) -> None:
        entries = [
            _entry(run_id="ok-1"),
            _entry(run_id="ok-2"),
            _entry(run_id="ok-3"),
            _entry(run_id="ok-4"),
            _entry(run_id="ok-5"),
            _entry(run_id="abandoned", status="abandoned"),
            _entry(run_id="failed", status="failed"),
            _entry(run_id="skipped", status="skipped"),
        ]
        result = evaluate_promotion_gate(
            entries, PromotionGateConfig(min_runs_required=1)
        )
        assert result.runs_evaluated == 5
        assert result.passed is True
        assert result.reason == "ok"

    def test_manual_and_backfill_runs_are_ignored(self) -> None:
        entries = [
            _entry(run_id="manual", kind="manual"),
            _entry(run_id="backfill", kind="backfill"),
        ] + [_entry(run_id=f"s-{i}") for i in range(5)]
        result = evaluate_promotion_gate(
            entries, PromotionGateConfig(min_runs_required=1)
        )
        # Only the 5 scheduled runs are inspected.
        assert result.runs_evaluated == 5

    def test_window_clamps_inspected_runs(self) -> None:
        entries = [_entry(run_id=f"r-{i}") for i in range(30)]
        result = evaluate_promotion_gate(
            entries, PromotionGateConfig(window_runs=10, min_runs_required=1)
        )
        assert result.runs_evaluated == 10


# ── Pass / fail outcomes ──────────────────────────────────────────────


class TestPromotionGateOutcomes:
    """The three failure modes plus the success mode."""

    def test_insufficient_runs_fails_gate(self) -> None:
        entries = [_entry(run_id="r-1"), _entry(run_id="r-2")]
        result = evaluate_promotion_gate(
            entries, PromotionGateConfig(min_runs_required=5)
        )
        assert result.passed is False
        assert result.reason == "insufficient_runs"
        assert result.runs_evaluated == 2

    def test_all_success_passes(self) -> None:
        entries = [_entry(run_id=f"r-{i}") for i in range(5)]
        result = evaluate_promotion_gate(
            entries, PromotionGateConfig(min_runs_required=5)
        )
        assert result.passed is True
        assert result.reason == "ok"

    def test_single_unexpected_failure_fails_gate(self) -> None:
        # Even one unexpected failure in the window is an immediate
        # fail — the acceptance criterion says: "gate fails on
        # unexpected-failure even when the raw degraded ratio is low".
        entries = [
            _entry(
                run_id="bad",
                severity="unexpected_failure",
                reasons=["invalid_note_state"],
            ),
        ] + [_entry(run_id=f"ok-{i}") for i in range(10)]
        result = evaluate_promotion_gate(entries, PromotionGateConfig())
        assert result.passed is False
        assert result.reason == "unexpected_failure_present"
        assert len(result.unexpected_failure_runs) == 1
        assert result.unexpected_failure_runs[0]["run_id"] == "bad"

    def test_unexpected_failure_beats_high_lossy_ratio_in_reason(self) -> None:
        # If both conditions would trip, ``unexpected_failure_present``
        # wins because it's the more actionable signal.
        entries = [
            _entry(
                run_id="bad",
                severity="unexpected_failure",
                reasons=["invalid_note_state"],
            ),
        ] + [
            _entry(
                run_id=f"lossy-{i}",
                severity="expected_lossy",
                reasons=["archive_acquisition"],
            )
            for i in range(9)
        ]
        result = evaluate_promotion_gate(entries, PromotionGateConfig())
        assert result.reason == "unexpected_failure_present"

    def test_expected_lossy_under_threshold_passes(self) -> None:
        # 4 lossy + 6 success = 0.4 ratio; threshold is 0.5 → passes.
        entries = [
            _entry(
                run_id=f"lossy-{i}",
                severity="expected_lossy",
                reasons=["archive_acquisition"],
            )
            for i in range(4)
        ] + [_entry(run_id=f"ok-{i}") for i in range(6)]
        result = evaluate_promotion_gate(
            entries, PromotionGateConfig(max_expected_lossy_ratio=0.5)
        )
        assert result.passed is True
        assert result.reason == "ok"
        assert result.expected_lossy_ratio == 0.4

    def test_ratio_exactly_at_threshold_passes(self) -> None:
        # 5 lossy + 5 success = exactly 0.5 → passes because the
        # comparison is strict ``>`` (only ratios strictly above the
        # threshold fail), so an operator setting ``max=0.5`` does
        # not see gate flap from a clean 50/50 split.
        entries = [
            _entry(
                run_id=f"lossy-{i}",
                severity="expected_lossy",
                reasons=["archive_acquisition"],
            )
            for i in range(5)
        ] + [_entry(run_id=f"ok-{i}") for i in range(5)]
        result = evaluate_promotion_gate(
            entries, PromotionGateConfig(max_expected_lossy_ratio=0.5)
        )
        assert result.passed is True

    def test_expected_lossy_above_threshold_fails_gate(self) -> None:
        # 7 lossy + 3 success = 0.7 ratio; threshold is 0.5 → fail.
        entries = [
            _entry(
                run_id=f"lossy-{i}",
                severity="expected_lossy",
                reasons=["archive_acquisition"],
            )
            for i in range(7)
        ] + [_entry(run_id=f"ok-{i}") for i in range(3)]
        result = evaluate_promotion_gate(
            entries, PromotionGateConfig(max_expected_lossy_ratio=0.5)
        )
        assert result.passed is False
        assert result.reason == "expected_lossy_above_threshold"
        assert result.expected_lossy_ratio == 0.7


# ── Severity fallback ─────────────────────────────────────────────────


class TestLegacyEntryFallback:
    """Entries written before #164 lack ``degradation_severity``."""

    def test_legacy_entry_uses_classify_from_reasons(self) -> None:
        # Legacy entry: no degradation_severity field, but reasons
        # list contains an unexpected-failure reason — gate must
        # still classify it as unexpected_failure and hard-fail.
        entries = [
            _entry(
                run_id="legacy",
                severity=None,  # simulate missing field
                reasons=["invalid_note_state"],
            ),
        ] + [_entry(run_id=f"ok-{i}") for i in range(5)]
        result = evaluate_promotion_gate(entries, PromotionGateConfig())
        assert result.reason == "unexpected_failure_present"

    def test_legacy_clean_entry_classified_as_success(self) -> None:
        entries = [
            _entry(run_id="legacy", severity=None, reasons=[]),
        ] + [_entry(run_id=f"ok-{i}") for i in range(5)]
        result = evaluate_promotion_gate(entries, PromotionGateConfig())
        assert result.passed is True
        assert result.severity_counts["success"] == 6


# ── Summary rendering ─────────────────────────────────────────────────


class TestFormatGateSummary:
    """The CLI summary surfaces the verdict + supporting numbers."""

    def test_pass_summary_lists_verdict_and_counts(self) -> None:
        entries = [_entry(run_id=f"r-{i}") for i in range(5)]
        result = evaluate_promotion_gate(
            entries, PromotionGateConfig(min_runs_required=1)
        )
        text = format_gate_summary(result, PromotionGateConfig(min_runs_required=1))
        assert "PASS" in text
        assert "reason          : ok" in text
        assert "runs_evaluated  : 5" in text
        assert "success=5" in text

    def test_fail_summary_includes_offending_run_ids(self) -> None:
        entries = [
            _entry(
                run_id="bad-run-1",
                severity="unexpected_failure",
                reasons=["invalid_note_state", "archive_acquisition"],
                profile="ai-agents",
            ),
        ] + [_entry(run_id=f"ok-{i}") for i in range(5)]
        result = evaluate_promotion_gate(entries, PromotionGateConfig())
        text = format_gate_summary(result, PromotionGateConfig())
        assert "FAIL" in text
        assert "unexpected_failure_present" in text
        # The offending run is listed by id + profile + reasons.
        assert "bad-run-1" in text
        assert "ai-agents" in text
        assert "invalid_note_state" in text

    def test_top_reasons_block_appears(self) -> None:
        entries = [
            _entry(
                run_id=f"r-{i}",
                severity="expected_lossy",
                reasons=["archive_acquisition", "source_acquisition"],
            )
            for i in range(5)
        ]
        result = evaluate_promotion_gate(entries, PromotionGateConfig())
        text = format_gate_summary(result, PromotionGateConfig())
        assert "top reasons" in text
        assert "archive_acquisition=5" in text
        assert "source_acquisition=5" in text

    def test_empty_window_summary_is_safe(self) -> None:
        result = evaluate_promotion_gate([], PromotionGateConfig(min_runs_required=5))
        text = format_gate_summary(result, PromotionGateConfig())
        assert "FAIL" in text
        assert "insufficient_runs" in text
        assert "runs_evaluated  : 0" in text


# ── filter_stall is tolerated by the gate (issue #326) ────────────────


def _stall(run_id: str, *extra_reasons: str, profile: str = "alpha") -> dict[str, Any]:
    """A ledger entry as written for a ``filter_stall`` run.

    The ledger still records ``unexpected_failure`` for it; only the
    gate reads it differently.
    """
    return _entry(
        run_id=run_id,
        severity="unexpected_failure",
        reasons=[*extra_reasons, "filter_stall"],
        profile=profile,
    )


class TestFilterStallIsTolerated:
    """``filter_stall`` alone never fails the gate."""

    def test_filter_stall_only_runs_do_not_fail_the_gate(self) -> None:
        entries = [_stall(f"stall-{i}") for i in range(8)] + [
            _entry(run_id=f"ok-{i}") for i in range(12)
        ]

        result = evaluate_promotion_gate(entries, PromotionGateConfig())

        assert result.passed is True
        assert result.reason == "ok"
        assert result.unexpected_failure_runs == []

    def test_filter_stall_runs_get_their_own_count(self) -> None:
        entries = [_stall(f"stall-{i}") for i in range(3)] + [
            _entry(run_id=f"ok-{i}") for i in range(4)
        ]

        result = evaluate_promotion_gate(entries, PromotionGateConfig())

        assert result.severity_counts == {
            "success": 4,
            "expected_lossy": 0,
            "filter_stall": 3,
            "unexpected_failure": 0,
        }

    def test_filter_stall_runs_do_not_count_toward_the_lossy_ratio(self) -> None:
        # A quiet weekend: most of the window stalled, nothing was lossy.
        entries = [_stall(f"stall-{i}") for i in range(13)] + [
            _entry(run_id=f"ok-{i}") for i in range(7)
        ]

        result = evaluate_promotion_gate(entries, PromotionGateConfig())

        assert result.expected_lossy_ratio == 0.0
        assert result.passed is True

    def test_filter_stall_beside_a_lossy_reason_counts_as_lossy(self) -> None:
        entries = [_stall(f"both-{i}", "source_acquisition") for i in range(3)] + [
            _entry(run_id=f"ok-{i}") for i in range(2)
        ]

        result = evaluate_promotion_gate(entries, PromotionGateConfig())

        assert result.severity_counts["expected_lossy"] == 3
        assert result.severity_counts["filter_stall"] == 0
        assert result.reason == "expected_lossy_above_threshold"

    def test_filter_stall_beside_another_unexpected_reason_still_fails(self) -> None:
        entries = [_stall("bad", "invalid_note_state")] + [
            _entry(run_id=f"ok-{i}") for i in range(6)
        ]

        result = evaluate_promotion_gate(entries, PromotionGateConfig())

        assert result.reason == "unexpected_failure_present"
        assert [r["run_id"] for r in result.unexpected_failure_runs] == ["bad"]

    @pytest.mark.parametrize(
        "reason",
        [
            "filter_error",
            "fetch_stall",
            "ingestion_stall",
            "invalid_url_stall",
            "dedup_cache_lookup",
        ],
    )
    def test_other_unexpected_reasons_still_fail(self, reason: str) -> None:
        entries = [
            _entry(run_id="bad", severity="unexpected_failure", reasons=[reason])
        ] + [_entry(run_id=f"ok-{i}") for i in range(6)]

        result = evaluate_promotion_gate(entries, PromotionGateConfig())

        assert result.reason == "unexpected_failure_present"

    def test_legacy_filter_stall_entry_without_severity_is_tolerated(self) -> None:
        legacy = {
            "run_id": "legacy",
            "profile": "alpha",
            "kind": "scheduled",
            "status": "completed",
            "degraded_reasons": ["filter_stall"],
        }
        entries = [legacy] + [_entry(run_id=f"ok-{i}") for i in range(5)]

        result = evaluate_promotion_gate(entries, PromotionGateConfig())

        assert result.passed is True
        assert result.severity_counts["filter_stall"] == 1

    def test_unrecognised_persisted_severity_is_regraded_from_reasons(self) -> None:
        odd = _entry(run_id="odd", severity="not_applicable", reasons=["filter_stall"])
        entries = [odd] + [_entry(run_id=f"ok-{i}") for i in range(5)]

        result = evaluate_promotion_gate(entries, PromotionGateConfig())

        assert result.severity_counts["filter_stall"] == 1
        assert result.passed is True

    def test_a_window_of_nothing_but_filter_stall_passes(self) -> None:
        # Deliberate (#326): the gate does not escalate a stall streak, so
        # it cannot see a filter that rejects everything on every profile.
        entries = [_stall(f"stall-{i}") for i in range(20)]

        result = evaluate_promotion_gate(entries, PromotionGateConfig())

        assert result.passed is True
        assert result.severity_counts["filter_stall"] == 20

    def test_summary_shows_the_filter_stall_count(self) -> None:
        entries = [_stall(f"stall-{i}") for i in range(2)] + [
            _entry(run_id=f"ok-{i}") for i in range(5)
        ]
        result = evaluate_promotion_gate(entries, PromotionGateConfig())

        text = format_gate_summary(result, PromotionGateConfig())

        assert "PASS" in text
        assert "filter_stall=2" in text

    def test_stall_beside_a_reason_the_gate_does_not_know_still_fails(self) -> None:
        # A newer ledger writer graded the run unexpected_failure for a
        # reason this gate has never heard of; the gate must not talk
        # itself out of that verdict by setting the stall aside.
        entries = [_stall("skewed", "reason_from_a_newer_writer")] + [
            _entry(run_id=f"ok-{i}") for i in range(4)
        ]

        result = evaluate_promotion_gate(entries, PromotionGateConfig())

        assert result.passed is False
        assert result.reason == "unexpected_failure_present"
        assert [e["run_id"] for e in result.unexpected_failure_runs] == ["skewed"]

    def test_legacy_stall_beside_an_unknown_reason_still_fails(self) -> None:
        entries = [
            _entry(
                run_id="legacy-skewed",
                severity=None,
                reasons=["reason_from_a_newer_writer", "filter_stall"],
            )
        ] + [_entry(run_id=f"ok-{i}") for i in range(4)]

        result = evaluate_promotion_gate(entries, PromotionGateConfig())

        assert result.passed is False
        assert result.severity_counts["unexpected_failure"] == 1

    def test_unknown_reason_without_a_stall_keeps_the_ledger_verdict(self) -> None:
        entries = [
            _entry(
                run_id="lossy-unknown",
                severity="expected_lossy",
                reasons=["reason_from_a_newer_writer"],
            )
        ] + [_entry(run_id=f"ok-{i}") for i in range(4)]

        result = evaluate_promotion_gate(entries, PromotionGateConfig())

        assert result.passed is True
        assert result.severity_counts["expected_lossy"] == 1

    def test_stalled_runs_are_counted_per_profile(self) -> None:
        entries = [
            _stall("s1", profile="morrow"),
            _stall("s2", profile="morrow"),
            _stall("s3", "source_acquisition", profile="ai-coding"),
        ] + [_entry(run_id=f"ok-{i}", profile="ai-agents") for i in range(5)]

        result = evaluate_promotion_gate(entries, PromotionGateConfig())

        assert result.top_drivers["filter_stall_profiles"] == {
            "morrow": 2,
            "ai-coding": 1,
        }

    def test_summary_names_the_profiles_that_stalled(self) -> None:
        def window(stalled_profile: str) -> str:
            entries = [_stall("s1", profile=stalled_profile)] + [
                _entry(run_id=f"ok-{i}", profile=p)
                for i, p in enumerate(["ai-coding", "morrow"] * 3)
            ]
            result = evaluate_promotion_gate(entries, PromotionGateConfig())
            return format_gate_summary(result, PromotionGateConfig())

        assert "  stalled profiles: morrow=1" in window("morrow")
        assert "  stalled profiles: ai-coding=1" in window("ai-coding")

    def test_summary_lists_every_stalled_profile_most_stalled_first(self) -> None:
        profiles = ["p1", "p2", "p3", "p4", "p5", "p6", "p7"]
        entries = [_stall(f"s-{p}", profile=p) for p in profiles]
        entries.append(_stall("s-p7-again", profile="p7"))

        result = evaluate_promotion_gate(entries, PromotionGateConfig())
        text = format_gate_summary(result, PromotionGateConfig())

        assert "  stalled profiles: p7=2 p1=1 p2=1 p3=1 p4=1 p5=1 p6=1" in text

    def test_summary_has_no_stalled_profiles_line_without_a_stall(self) -> None:
        entries = [_entry(run_id=f"ok-{i}") for i in range(5)]

        result = evaluate_promotion_gate(entries, PromotionGateConfig())
        text = format_gate_summary(result, PromotionGateConfig())

        assert "stalled profiles" not in text

    def test_stalled_run_without_a_profile_is_tolerated_but_not_attributed(
        self,
    ) -> None:
        nameless = _stall("s-nameless", profile="")
        nameless["degraded_reasons"].append(None)
        entries = [nameless, _stall("s-morrow", profile="morrow")] + [
            _entry(run_id=f"ok-{i}") for i in range(5)
        ]

        result = evaluate_promotion_gate(entries, PromotionGateConfig())

        assert result.passed is True
        assert result.severity_counts["filter_stall"] == 2
        assert result.top_drivers["filter_stall_profiles"] == {"morrow": 1}
