# Influx Agent Instructions

## Architecture guardrails & generated docs

`docs/generated/` holds generated views of the code — component diagram, domain
model, and per-component drill-down pages (indexed by `docs/generated/README.md`)
— produced by `tests/guardrail/` (renamed from `tests/meta/`) and drift-checked
in CI:

- `make diagrams` regenerates everything (it just runs `pytest tests/guardrail/ -q`).
  Note `make test` runs the same tests, so a test run rewrites `docs/generated/`
  as a side effect — commit the result if it changed.
- The CI job `diagrams` fails when the committed files disagree with what the
  code generates. Fix: `make diagrams`, commit. The same job measures the PR's
  base and head and runs the quality review; `make metrics-diff CHECK=1` is the
  local equivalent.
- The architecture-metrics snapshot is **not** committed: it is measured on
  demand (`scripts/measure.py`) and written locally to the git-ignored
  `.guardrail/`. Never add `metrics.json`/`metrics.md` to `docs/generated/`.
- `docs/architecture.toml` is the source of truth for components, tiers,
  domain-model scanning, and the accepted metric budgets. Adding a new module,
  component, or model? The guardrail orphan/completeness checks fail until you map
  it there.
- Directional import rules (Entrypoints → Core → Foundation) are enforced by
  import-linter (`pyproject.toml [tool.importlinter]`, checked by
  `test_layering_contract.py`); `tests/guardrail/` also carries the repo-specific
  `test_no_stubs.py` and `test_v1_gate.py` guards.
- This is the portable "diagrams as tests" kit; `tests/guardrail/AGENTS.md` has the
  generator contracts. The kit's optional tool-catalog and container adapters are
  not enabled here (influx is an MCP client to Lithos; its stores are file-based
  with no central store-config to anchor a container view to).

## Agent skills

### Issue tracker

Issues and PRDs are tracked in GitHub Issues for `agent-lore/influx`. See `docs/agents/issue-tracker.md`.

### Triage labels

Use the default Matt Pocock skills triage label vocabulary. See `docs/agents/triage-labels.md`.

### Domain docs

This is a single-context repo. Read root `CONTEXT.md` and `docs/adr/` if present, plus `docs/SPECIFICATION.md` as the current source of truth. See `docs/agents/domain.md`.

## Guardrail policy

Guardrails support maintainability; passing a metric alone is not evidence of
good design. Dependency restrictions, cycle limits, and private-access contracts
are architectural invariants. Size, complexity, and dependency counts are review
thresholds: do not split cohesive code, extract a helper, or add a forwarding
layer just to meet a number. Refactor when the result is a deeper module: more
behaviour behind a smaller interface, which callers and tests use without knowing
what is inside. That can mean extracting a piece with its own name and its own
reason to change, or merging small modules that only make sense read together.
Imagine deleting the new piece: if its code would simply move back into its one
caller, nothing was separated. Do not extract a function only so that a test can
reach it: test through the interface. The thresholds only say "too big", so a
change that adds modules, functions and dependencies while moving no number is
not an improvement.

`[policies]` classifies the accepted budgets; `[review]` holds per-entity thresholds
and optional gates on new/worsened findings and new cross-component dependencies,
each judged against the PR base. If keeping code together is clearer, add **one
file** under `docs/architecture-exceptions/` (metric, target, reason, review, and a
limit for numeric metrics) in the same PR — one file per exception, so parallel
PRs never edit the same lines. `[budgets]` holds ratchets: repository-wide counts
that no per-entity check covers (cycles, private reaches across seams), set to
today's count and lowered as it falls. What `[review]` judges per function,
module or dependency is not a budget. Never automatically raise budgets or bypass
an invariant.
`enforce_new` and `enforce_new_edges` are on: the `diagrams` CI job fails a PR
that adds a function or module over a `[review]` threshold, pushes an existing
one across it, or adds a dependency between two components, unless it carries
an exception (for a dependency: metric `component_edge`, target
`"Source -> Target"`, a reason and a review reference). `enforce_worsened` is
off, so growth in code that is already over a threshold is reported in the job
summary but does not fail the PR.
Run `make metrics-diff CHECK=1` to run the same comparison locally.
See `docs/quality-guide.md` for the migration and evidence contracts.

A module that passed a threshold because shallow ones were merged into it is
accepted the same way, and the merge is the reason. An exception file is a
decision already made, as an architecture decision record is: an architecture
review reads `docs/architecture-exceptions/` and the components and tiers in
`docs/architecture.toml` before proposing a change, and reopens a decision only
by saying what has changed. `tests/guardrail/AGENTS.md` has the full policy.
