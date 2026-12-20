# Influx - Specification

Version: 0.1.0
Date: 2026-11-12
Status: Aligned with Implementation (maintained as a living document; the date is the last reconciliation against the code)

---

## 1. Goals

### 1.1 Primary Goals

1. **Profile-driven ingestion**: Collect research and technical content for configured interest profiles.
2. **Source coverage**: Ingest from arXiv Atom feeds and configured RSS/Atom feeds.
3. **Relevance filtering**: Use configured OpenAI-compatible model slots to score candidates before writing notes.
4. **Tiered enrichment**: Add structured summary, full text, and deep extraction sections according to per-profile score thresholds.
5. **Local archive**: Store source PDFs or HTML under a configured archive directory and link archived paths from notes.
6. **Lithos integration**: Write canonical Markdown notes to Lithos over MCP/SSE, deduplicate by cache lookup, and wire LCMA relationships after writes.
7. **Operator control**: Provide a local admin HTTP API plus CLI commands for validation, serving, manual runs, backfills, and recent run reporting.
8. **Operational safety**: Apply outbound HTTP guardrails, local-admin bind protection, per-profile run locks, and bounded shutdown.

### 1.2 Non-Goals

1. **Standalone knowledge store**: Influx does not persist its own knowledge corpus; Lithos is the note store.
2. **General feed reader UI**: There is no web UI for browsing candidates or notes.
3. **Native non-OpenAI model APIs**: Model calls use OpenAI-compatible `/chat/completions` JSON-mode semantics.
4. **User authentication**: The admin API is designed as a local admin surface, protected by bind-host policy rather than auth.
5. **Distributed scheduling**: Scheduler and coordinator state are in-process; this is a single-process service.
6. **Guaranteed source completeness**: RSS and arXiv fetches are best-effort within configured windows, retries, and provider limits.

### 1.3 Compatibility Policy

1. **Package metadata is authoritative**: Runtime `influx.__version__` is derived from installed package metadata.
2. **Note compatibility matters**: Influx-authored notes use a stable canonical Markdown structure and preserve user notes during rewrites.
3. **Config evolves through typed schema**: Runtime behavior is driven by `influx.toml` validated by Pydantic models.
4. **MCP contracts follow Lithos**: Tool envelopes and retry behavior are implemented in the Lithos client wrapper.

---

## 2. Architecture

### 2.1 Component Overview

```text
+-----------------------------------------------------------------+
|                            Influx                               |
|                                                                 |
|  CLI                                                            |
|  validate-config / serve / run / backfill / migrate-notes        |
|                         |                                       |
|                         v                                       |
|  FastAPI Admin API + InfluxService                              |
|  /live /ready /status /runs /runs/recent /backfills              |
|                         |                                       |
|        +----------------+----------------+                      |
|        v                                 v                      |
|  APScheduler                      ProbeLoop                     |
|  single cron dispatcher           cached Lithos + credentials   |
|        |                                                        |
|        v                                                        |
|  Coordinator + RunService                                       |
|  per-profile non-overlap, build RunPlan, drive Run.execute()     |
|        |                                                        |
|        v                                                        |
|  Run (five stages: repair, feedback, acquire, ingest, finalise)  |
|  Source.fetch_candidates -> Filter.score -> Source.acquire ->    |
|  Cascade.enrich -> Renderer.render -> LithosClient.write_note    |
|        |                                                        |
|        v                                                        |
|  Source Providers                                                |
|  arXiv fetch/filter/archive/extract + RSS fetch/filter/archive   |
|        |                                                        |
|        v                                                        |
|  LithosClient (MCP/SSE)                                          |
|  cache_lookup / write / list / task / retrieve / edge_upsert      |
+-----------------------------------------------------------------+
```

### 2.2 Runtime Flow

1. `serve` loads config, validates the local admin bind address, creates the FastAPI app, starts the probe loop, and starts the scheduler.
2. The scheduler registers one `influx-tick` cron dispatcher job. Each tick creates a fresh source provider/cache pair and runs profile runs **sequentially in declared config order** within the tick, optionally separated by `schedule.inter_profile_gap_seconds` and preceded by a uniform random delay of `[0, schedule.initial_jitter_seconds]` (issue #87 — avoids arXiv hour-boundary 429 clustering when multiple profiles share the same cron expression). The single shared `begin_fire` / `end_fire` window is preserved, so cross-profile fetch deduplication (R-8 / AC-09-D) still holds.
3. Manual `POST /runs` and `POST /backfills` requests acquire per-profile locks and spawn background run tasks.
4. The HTTP / scheduler entry points route through `scheduler.run_profile`, which builds a `RunPlan` via `RunPlan.for_request` and hands off to `RunService.execute()`. RunService checks the probe-time skip gates (`lithos_circuit_open`, `lcma_tools_unavailable`), opens the ledger entry + run-level metrics + tracer span, and delegates the body to `Run.execute()`.
5. `Run.execute()` walks five named stages — repair (skipped on backfill), feedback (negative examples + filter prompt), acquire (`Source.fetch_candidates` → `Filter.score` → `Source.acquire`), ingest (per item: `cache_lookup` → `Cascade.enrich` → `Renderer.render` → `LithosClient.write_note` → `LcmaWiring.wire`), finalise (assemble outcome + fire notifications when `plan.notify`). The Lithos task lifecycle (`task_create` / `task_complete`) brackets the body via an inner CM.
6. RunService records start, completion, failure, and basic run counts in the local run ledger and closes out lifecycle metrics.
7. A `RunKind.BACKFILL` request yields a backfill-shaped `RunPlan` (`skip_repair=True`, `skip_cache_hits=True`, `notify=False`) from `RunPlan.for_request`; the same Run / RunService machinery executes — backfill-specific gating lives in plan flags, not separate code paths.

### 2.3 In-Process State

- `Coordinator`: tracks busy profiles and prevents same-profile overlap.
- `ProbeLoop`: caches Lithos reachability and provider credential status for `/ready` and `/status`.
- `FetchCache`: deduplicates shared source fetches within a scheduled fire or HTTP-triggered run scope.
- `active_tasks`: tracks scheduler and HTTP background tasks for graceful shutdown.

### 2.4 Local Persistent State

- `RunLedger`: stores local operational run history under `storage.state_dir`.
- The ledger uses `active-runs.json` for in-flight runs and `runs.jsonl` for terminal run history.
- On service startup, any leftover active runs from a previous process are marked `abandoned`.
- The ledger is intentionally not stored in Lithos. It is service operational state rather than knowledge content.

---

## 3. Configuration

### 3.1 Discovery

Influx loads TOML config from:

1. `INFLUX_CONFIG`
2. `./influx.toml`
3. `~/.influx/influx.toml`
4. `/etc/influx/influx.toml`

Environment overrides are applied for selected runtime values. The complete annotated template is `influx.example.toml`.

### 3.2 Sections

- `[influx]`: `note_schema_version`, stamped as `schema:<version>` on Influx-authored notes.
- `[lithos]`: Lithos MCP endpoint and transport. Only `transport = "sse"` is supported.
- `[schedule]`: cron expression, timezone, misfire grace, shutdown grace, optional initial-tick jitter (`initial_jitter_seconds`), and optional inter-profile gap (`inter_profile_gap_seconds`).
- `[storage]`: archive directory, local state directory, retention setting (`retain_days`, validated but not consulted), max download size, and download timeout. `[storage.archive_policy]` adds per-domain acquisition modes (`blocked`, `rate_limited`, `skip`, `unsupported`) merged over a built-in default set (`include_defaults`).
- `[notifications]`: outbound timeout plus typed `[[notifications.webhooks]]` sinks. `notifications.webhook_url` remains as a legacy single-sink generic-digest fallback.
- `[security]`: outbound/private-IP and remote-admin bind policy.
- `[[profiles]]`: profile name, description, thresholds, and source configuration.
- `[providers.*]`: OpenAI-compatible provider base URLs, API-key environment variables, and extra headers.
- `[models.*]`: model slots for `filter`, `enrich`, and `extract`. Each slot names a provider and model and sets `temperature`, `max_tokens`, `request_timeout`, `max_retries`, `json_mode`, `json_schema_strict`, and `reasoning_effort` (§7.5).
- `[prompts.*]`: inline prompt text or prompt file paths for `filter`, `tier1_enrich`, and `tier3_extract`.
- `[filter]`: batch size and negative-example tuning.
- `[extraction]`: minimum extracted text lengths, thin-summary suppression threshold (`min_summary_chars`, default 80), and stripped HTML tags.
- `[resilience]`: retry, backoff, arXiv pacing, and Lithos write-conflict settings.
- `[feedback]`: negative feedback example limits.
- `[repair]`: repair sweep batch limit.
- `[telemetry]`: accepted and validated but not consulted; OpenTelemetry is controlled by environment variables only (§13.2).
- `[inbox]`: opt-in manual-submission intake (§17).

### 3.3 Validation Rules

- Profile names must match `^[a-z][a-z0-9-]{0,31}$`.
- Notification webhook names must match `^[a-z0-9][a-z0-9-]{0,63}$` and be unique within `notifications.webhooks`.
- Notification webhook URLs must use `http` or `https`.
- `generic_digest` only supports `event_mode = "digest"`.
- `agent_zero_notification_create` only supports `event_mode = "article"`.
- `agent_zero_message_async` requires a non-empty `context`.
- RSS URLs must use `http` or `https`; RSS `source_tag` is `rss` or `blog`.
- Prompt entries must specify exactly one of `text` or `path`.
- Relative prompt paths are resolved relative to the config file.
- Prompt variables are validated at load time:
  - `filter`: `profile_description`, `negative_examples`, `min_score_in_results`
  - `tier1_enrich`: `title`, `abstract`, `profile_summary`
  - `tier3_extract`: `title`, `full_text`
- Provider API keys are checked during normal config loading when `api_key_env` is set.
- `validate-config` additionally dry-calls JSON-mode model slots and dry-connects to Lithos when a Lithos URL is configured.

---

## 4. CLI

### 4.1 Commands

```bash
influx validate-config
influx serve
influx run --profile <profile>
influx backfill --profile <profile> --days <n> [--confirm]
influx backfill --profile <profile> --from <YYYY-MM-DD> --to <YYYY-MM-DD> [--confirm]
influx migrate-notes
```

### 4.2 Behavior

- `validate-config`: prints the effective config JSON, checks JSON-mode model slots, and verifies Lithos SSE connectivity.
- `serve`: runs the FastAPI admin API and scheduler under uvicorn.
- `run`: posts a manual run request to the local admin API.
- `backfill`: posts a backfill request to the local admin API. If the server returns `confirm_required`, the CLI retries only when `--confirm` was supplied.
- `migrate-notes`: prints the current configured `note_schema_version`.

### 4.3 Exit Codes

- `0`: success
- `1`: partial/conflict class, including busy profile responses
- `2`: runtime failure
- `64`: usage/configuration error

---

## 5. Admin HTTP API

The admin API is intended to bind to loopback by default. Non-loopback bind hosts require `security.allow_remote_admin = true`.

### 5.1 Environment

- `INFLUX_ADMIN_BIND_HOST`: bind host, default `127.0.0.1`
- `INFLUX_ADMIN_PORT`: bind port, default `8080`

### 5.2 Endpoints

- `GET /live`: always returns `200 {"live": true}` while the process is alive.
- `GET /ready`: returns `200` when cached probes are ready, otherwise `503`.
- `GET /status`: returns process status, readiness, version, dependency probe states, and per-profile scheduler, busy, and last-run state. When the inbox is wired it also includes an `inbox` block (`enabled`, `pending`, `in_flight`, `awaiting_retry`, `last_tick_at`, `last_tick_outcome`) sourced from cached tick state — never a per-request `lithos_task_list` (§17).
- `GET /runs/recent`: returns active runs and recent terminal run ledger entries. Query parameters are `limit` and `profile`.
- `POST /runs`: accepts `{"profile": "<name>"}` or `{"all_profiles": true}`.
- `POST /backfills`: accepts `{"profile": "<name>", "days": n}` or `{"profile": "<name>", "from": "...", "to": "..."}`; `all_profiles` is also supported.

### 5.3 Run and Backfill Semantics

- Unknown profiles return `422`.
- Busy profiles return `409` with `status="conflict"`, `error="profile_busy"`, the profile name, request ID, and any known active-run summary.
- Accepted jobs return `202` with `request_id`, `kind`, `scope`, and `submitted_at`.
- `all_profiles` acquires all profile locks before starting work. If any profile is busy, already-acquired locks are released and the request returns `409`.
- Backfill estimates are calculated as `days * categories * max_results_per_category`; estimates above 1000 require `confirm`.

### 5.4 Error Responses

Admin API errors use compact structured JSON, aligned with Lithos' `error`/`message` convention where it maps cleanly:

```json
{
  "status": "invalid_request",
  "error": "unknown_profile",
  "message": "Unknown profile: 'example'",
  "reason": "unknown_profile"
}
```

Validation errors include `detail`; conflict responses include `active_run` when the local run ledger can identify the conflicting run. Existing CLI compatibility aliases such as `reason` are retained.

---

## 6. Source Processing

### 6.1 arXiv

The arXiv provider:

1. Builds category queries against `https://export.arxiv.org/api/query`.
2. Applies configured `max_results_per_category`, lookback windows, and backfill date ranges.  The lookback window is `lookback_days` of submissions counted back from the newest paper the API returned, not from the wall clock: `published` is the submission time, and arXiv announces a paper one to three days after it (longer over a holiday), so a wall-clock window held nothing from Saturday to Monday (issue #327).  On a day without a new release the same papers are returned again, re-scored by the filter and dropped by dedup.  Because a feed that stops advancing therefore still returns items, the fetch logs a WARNING (`newest arXiv entry is N days old`) when the newest paper is more than 7 days old.
3. Fetches Atom feeds via guarded HTTP.
4. Retries transient failures with configured backoff and handles HTTP 429 with the configured arXiv backoff.
5. Parses entries into `ArxivItem` records.
6. Scores candidates with the batched filter scorer.
7. Drops candidates missing from the filter response or below the profile relevance threshold.
8. Archives the PDF under `archive_dir/arxiv/YYYY/MM/<arxiv-id>.pdf`.
9. Builds canonical notes with score-gated enrichment.

Archive failures do not abort note creation. The note is tagged `influx:archive-missing` and `influx:repair-needed`, and the Archive section is left empty.

Issue #149: archive acquisition consults a per-domain policy registry built from `[storage.archive_policy]`. Domains classified as `blocked` (HTTP 403 / WAF challenge), `rate_limited` (HTTP 429 under normal cadence), or `skip` (no attempt made at all) produce distinct note tags — `influx:archive-blocked`, `influx:archive-rate-limited`, or `influx:archive-skipped-by-policy` — alongside the generic `influx:archive-missing`. `blocked` and `skip` notes additionally carry `influx:archive-terminal` **at acquisition time** so the repair sweep stops re-attempting the doomed path. A fourth mode, `unsupported` (issue #161), also makes no attempt but tags `influx:archive-unsupported` + `influx:archive-terminal` **without** `influx:archive-missing`, so domains that systematically refuse archive acquisition (e.g. `openai.com`) do not degrade the run. The defaults set covers staging hot offenders (`science.org`, `alignmentforum.org`, `therobotreport.com`, …).

### 6.2 RSS and Atom Feeds

The RSS provider:

1. Fetches configured feed URLs via guarded HTTP.
2. Parses RSS/Atom entries with `feedparser`.
3. Preserves each feed's configured `source_tag`.
4. Scores feed items with the configured filter model.
5. Drops items missing from the filter response or below relevance.
6. Archives article HTML under `archive_dir/<source_tag>/YYYY/MM/<feed-slug>-YYYY-MM-DD-<url-hash>.html`.
7. Extracts article text with fallback to feed summary.
8. Builds canonical notes with score-gated enrichment.

### 6.3 Fetch Deduplication

Within a run scope, shared arXiv category/window fetches and shared RSS feed bytes are cached so multiple profiles do not refetch the same upstream source. Scheduled ticks use a fresh cache per tick.

---

## 7. Filtering and Enrichment

### 7.1 Filter Model

The filter model uses the `models.filter` slot and expects JSON content matching:

```json
{
  "results": [
    {
      "id": "candidate-id",
      "score": 1,
      "tags": ["tag"],
      "reason": "short reason"
    }
  ]
}
```

Scores must be 1 through 10. Tags are limited to five per result. Failed filter batches are skipped rather than ingested with a default score.

### 7.2 Tier 1 Enrichment

For candidates with `score >= thresholds.relevance`, Influx attempts Tier 1 enrichment with `models.enrich`. The JSON content must validate as:

```json
{
  "contributions": ["..."],
  "method": "...",
  "result": "...",
  "relevance": "..."
}
```

`contributions` must contain 1 to 6 items.

### 7.3 Tier 2 Full Text

For candidates with `score >= thresholds.full_text`, Influx attempts full-text extraction:

- arXiv: HTML/PDF extraction cascade via the arXiv extraction pipeline.
- RSS/blog: article extraction via the web article extractor.

When extraction succeeds, notes include `full-text` and a `## Full Text` section. When extraction fails, notes remain summary/abstract-only and may be tagged for repair.

An inbox submission with `force` / `tier: "full"` (§17.1, ADR 0002) runs its dispatch with these gates lowered to the item's score; scheduled, manual and backfill runs always use the Profile's thresholds.

### 7.4 Tier 3 Deep Extraction

For candidates with `score >= thresholds.deep_extract` and available full text, Influx calls `models.extract`. The JSON content must validate as:

```json
{
  "claims": ["..."],
  "datasets": ["..."],
  "builds_on": ["..."],
  "open_questions": ["..."],
  "potential_connections": ["..."]
}
```

`claims` must contain 1 to 10 items. Other lists contain 0 to 10 items. Each item is trimmed and truncated to 500 characters. Notes render claims, datasets, builds-on, and open-questions sections. `potential_connections` is validated with the rest of the response but nothing reads it afterwards: it is not rendered in the note and is not used for LCMA edges.

### 7.5 Model Slot Request Shape

All three slots send an OpenAI-compatible `/chat/completions` request built by `llm_request.build_chat_request`:

- `json_mode = true` sends `response_format = {"type": "json_object"}`.
- `json_schema_strict = true` sends the structured-outputs `json_schema` response format pinning the caller's output schema instead. It needs a provider and model that support structured outputs, and falls back to `json_object` when the caller has no schema to pin.
- `reasoning_effort` (`none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`) is sent only when the slot sets it. Leave it unset for models without a reasoning mode.
- `temperature` is sent only when `reasoning_effort` is unset or `"none"`, because reasoning models reject sampling parameters while reasoning is on.
- `max_tokens` is sent only when set. With reasoning on, hidden reasoning tokens count against it.

A model or slot-setting change is measured with the eval harness before it ships; see `docs/operations/model-evals.md`.

---

## 8. Archive Storage

### 8.1 Layout

Archive paths are relative POSIX paths rendered in the note's `## Archive` section.

```text
<archive_dir>/
+-- arxiv/YYYY/MM/<arxiv-id>.pdf
+-- rss/YYYY/MM/<feed-slug>-YYYY-MM-DD-<url-hash>.html
+-- blog/YYYY/MM/<feed-slug>-YYYY-MM-DD-<url-hash>.html
```

### 8.2 Safety

- Archive source names must be valid slugs.
- Item IDs are rejected if they contain path traversal or absolute-path components.
- Resolved paths must remain under `archive_dir`.
- Downloads use the guarded HTTP client with scheme checks, DNS/private-IP checks, timeouts, content-type checks, and max response size enforcement.

---

## 8A. Local Run Ledger

### 8A.1 Layout

The run ledger is written under `storage.state_dir`, which defaults to `/state`.

```text
<state_dir>/
+-- active-runs.json
+-- runs.jsonl
```

`active-runs.json` is a JSON object keyed by `run_id`. `runs.jsonl` is append-only JSON Lines history for terminal runs.

### 8A.2 Entry Fields

Ledger entries include:

- `run_id`
- `profile`
- `kind`: `scheduled`, `manual`, `backfill`, or `inbox`
- `status`: `running`, `completed`, `failed`, `skipped`, or `abandoned`
- `run_range`
- `started_at`
- `completed_at`
- `duration_seconds`
- `sources_checked`
- `ingested`
- `fetched_total`
- `error`
- `degraded`: true exactly when `degraded_reasons` is non-empty
- `degraded_reasons` (§13.1)
- `degradation_severity`: `success`, `expected_lossy`, `unexpected_failure`, or `not_applicable` for failed and skipped runs
- `degradation_summary`: bounded top-N breakdowns by source, domain and failure kind
- per-run evidence: `filter_errors_total`, `invalid_url_rejections_total`, `archive_failures_total`, `summary_thin_drops_total`, `empty_source_writes_total`, `source_acquisition_errors`, `source_cooldown_skips`, `dedup_lookup_errors`, `source_retry_counts`, `tier3_fallbacks`

The completion fields are written from one `RunCompletionAssessment` (`src/influx/run_assessment.py`), built by `RunLedger.complete` from the Run's `RunEvidence`. The same assessment supplies the `influx_run_completions_total` labels and the `run flagged` / `run completed` log lines, so the three agree.

### 8A.3 Semantics

- Manual single-profile runs use the HTTP `request_id` as the ledger `run_id`.
- Multi-profile manual and backfill requests derive per-profile ledger IDs from the parent request ID.
- Scheduled runs generate a UUID.
- Completed runs record `sources_checked` and `ingested` when available.
- Failed runs record the exception type and message.
- Skipped runs (`RunLedger.skip`) never started any source-fetch, LLM, or write work because a circuit breaker opened first; `error` records the reason (`lithos_unhealthy` or `lcma_tools_unavailable`, see §13.1) and `sources_checked` / `ingested` are null. Distinct from `failed`, which means the run started and crashed.
- Active runs left behind by a previous process are marked `abandoned` on startup.

---

## 9. Canonical Note Format

Influx writes canonical Markdown notes through Lithos.

### 9.1 Frontmatter

```yaml
---
note_type: summary
namespace: influx
source_url: <normalised source URL>
tags:
  - profile:<profile>
  - source:<source>
  - ingested-by:influx
  - schema:<note_schema_version>
confidence: <float>
---
```

Influx-authored notes must include `ingested-by:influx`. Notes with an archive path must not also carry `influx:archive-missing`.

### 9.2 Body Shape

```markdown
# <Title>

## Archive
path: <relative/archive/path>

## Summary
...

## Full Text
...

## Claims
...

## Datasets & Benchmarks
...

## Builds On
...

## Open Questions
...

## Profile Relevance
### <profile>
Score: <score>/10
<reason>

## User Notes
```

Omitted sections:

- `## Summary` is omitted when neither Tier 1 enrichment nor plain summary is available.
- `## Full Text` is omitted when full text is unavailable.
- Tier 3 sections are omitted when Tier 3 extraction is unavailable.
- `## Repair` (§11.1) sits between `## Open Questions` and `## Profile Relevance` and is written by the repair sweep and carried forward on re-ingest; a note the sweep has never touched has none.
- `## Profile Relevance` is always emitted, even when empty.
- `## User Notes` is always appended and is preserved byte-exactly on rewrites.

### 9.3 Tags

Common tags include:

- `profile:<profile>`
- `source:arxiv`, `source:rss`, or `source:blog`
- `arxiv-id:<id>` for arXiv notes
- `feed-slug:<slug>` for RSS/blog notes
- `ingested-by:influx`
- `schema:<note_schema_version>`
- `text:abstract-only`, `text:html`, or `text:pdf`
- `full-text`
- `influx:deep-extracted`
- `influx:archive-missing`
- `influx:archive-blocked` (issue #149 — domain policy `blocked`)
- `influx:archive-rate-limited` (issue #149 — domain policy `rate_limited`)
- `influx:archive-skipped-by-policy` (issue #149 — domain policy `skip`)
- `influx:archive-terminal`
- `influx:repair-needed`
- `influx:text-terminal`
- `influx:tier2-terminal`
- `influx:tier3-terminal`

---

## 10. Lithos Integration

### 10.1 Transport and Identity

Influx uses MCP over SSE. Lithos refuses a write by an agent id that is not registered (`agent_not_registered`), and `lithos_edge_upsert` checks `provenance_actor` as the agent. So on every new connection `LithosClient` calls `lithos_agent_register` once for each id it writes under (type `ingestion-pipeline`):

- `influx` (`Influx Pipeline`): notes, Run tasks, and LCMA retrieval;
- `influx-lcma-retrieve` and `influx-tier3-builds-on`: the `provenance_actor` of its `related_to` and `builds_on` edges;
- the inbox client also registers `[inbox] agent_id` (default `influx-inbox`, `Influx Inbox`), which it claims, updates and completes InboxTasks as.

Re-registering is idempotent. A refused registration (a malformed or case-variant id) is logged as a warning and does not drop the connection. `[inbox] agent_id` must be a Lithos agent id (lowercase letters, digits and hyphens, at most 64 characters); config loading rejects anything else. The operator scripts register their own ids the same way: `influx-inbox-submit` (creates the InboxTask; the human submitter goes in `submitted_by`) and `influx-diagnose` (the default `--agent` for repairs, registered only by commands that delete or rewrite notes, so a read-only preview leaves the registry alone). A write Lithos refuses with its error envelope is an error, not a success: the submit script exits non-zero, and a refused edge raises `LCMAError` and is logged as an LCMA wiring failure.

Only SSE transport is supported.

### 10.2 Tools Used

Influx calls these Lithos tools through `LithosClient`:

- `lithos_agent_register`
- `lithos_cache_lookup`
- `lithos_write`
- `lithos_read`
- `lithos_list`
- `lithos_task_create`
- `lithos_task_complete`
- `lithos_retrieve`
- `lithos_edge_upsert`

### 10.3 Deduplication

Before writing, Influx calls `lithos_cache_lookup` using:

- `source_url`
- a composed query from title plus the first sentence of the abstract or summary

A response counts as a cache hit only when Lithos reports `match: "source_url"`, meaning it found a note stored under that URL in its own URL index. Lithos answers a `source_url` lookup from that index alone unless the caller sets `semantic_fallback`, which Influx never does. Any other hit (`match: "semantic"`, or no `match` at all from a Lithos older than lithos-core d0392561, whose unthresholded semantic fallback reported the nearest note as `hit: true`) is treated as a miss and logged as a warning, `cache_lookup hit ignored: not a source_url match`. Every caller (pre-acquire dedup, the source-URL fallback, slug-collision and `content_too_large` recovery, inbox cache-hit replay, `builds_on` resolution) goes through this check in `LithosClient.cache_lookup_body`. Note fields are read from `document` (`id`, `source_url`, `tags`).

Backfills skip cache hits entirely. Scheduled/manual runs skip a hit whose note already carries `profile:<profile>` or `influx:rejected:<profile>` (logged `action=skip-present`): the merge would add nothing, and acquiring would pay for download, extraction and enrichment only to be told `duplicate`. Every other hit is acquired and written so the Profile can merge into the existing note (§10.4). The run ledger's `cache_hits` counts every verified hit, including the ones that are skipped.

### 10.4 Write Envelope Handling

`lithos_write` results are parsed into `WriteResult` statuses. Lithos reports most outcomes in the top-level `status`, but `invalid_input` and `content_too_large` arrive as its standard error envelope `{"status": "error", "code": <outcome>, "message"}`; `lithos_client.write_status` folds both forms, for ingest writes and repair-sweep rewrites alike.

- `created` / `updated`: success; the note's `id` becomes `WriteResult.note_id`, used for LCMA hooks and the inbox `per_profile` result.
- `duplicate`: Lithos already holds this `source_url` and names that note in `duplicate_of.id`. Influx merges into it (FR-NOTE-6, `influx.note_merge`): it reads the note, and if it is Influx-authored (`ingested-by:influx`) and was read with a `version`, unions the `profile:*` tags (the `influx:rejected:<profile>` guard still applies) and the `## Profile Relevance` entries, and keeps the richer body. A body ranks by whether it has `## Full Text` and Tier 3 content; the incoming body replaces the existing one only when it ranks strictly higher and keeps the existing `## Archive` path, taking the existing `## User Notes` and `## Repair` with it and replacing the Influx-owned tags. Otherwise the existing body and its Influx-owned tags stay, so a later, lower-scoring Profile cannot replace an earlier Profile's full text. Either way `influx:repair-needed` is kept if either side had it, so the repair sweep can re-derive what the merged note (and its new top score) still needs. Confidence is the higher of the two. The merged note is written back as an update by `id` with `expected_version` and the existing title (path, `source_url`, `note_type` and `namespace` are left to Lithos); a successful merge reports `updated`. When the merge adds nothing (the Profile is already on the note), the note can't be read, or it isn't Influx-authored, nothing is written and the outcome stays `duplicate`. The same applies when the `content_too_large` trim retry is the write that comes back `duplicate` (Lithos checks size before its `source_url` index), and to a `slug_collision` recovered as `duplicate` of the item's note (by the `source_url` pre-check or by squatter inspection). A merge that still fails is logged by the run as `article write skipped … cache_hit=true`.
- `invalid_input`: logged (with Lithos's `message`) and skipped.
- `slug_collision`: first, a `source_url` cache lookup (subject to the same-source check in §10.3). If it hits, Lithos already holds the URL and the outcome is `duplicate`. Otherwise recovery uses squatter-shape dispatch.  When Lithos returns the colliding `existing_id`, Influx reads that doc and routes:
  - **duplicate** — squatter carries matching `arxiv-id:<id>` tag or matching `source_url` → treat as `duplicate` outcome (the URL/cache dedup missed; metric `influx_slug_collision_dedup_recovery_total` ticks).
  - **reclaimable** — squatter is empty residue (no tags, no `source_url`, empty body, typically a stale aborted-write artefact) → `lithos_delete(existing_id)` then re-issue the original write (metric `influx_slug_collision_reclaimed_total`).
  - **distinct** — genuinely different paper that slugifies the same → fall back to the AC-05-D `[arXiv <id>]` (or `[<host>]`) suffix retry.  If THAT also collides and the suffixed-slug squatter is itself reclaimable, delete-and-retry once more.
  Anything still `slug_collision` after the chain is appended to `${storage.state_dir}/unresolved-slug-collisions.jsonl` and `influx_slug_collision_unresolved_total` ticks; operators inspect via `./scripts/influx-diagnose.py slug-collision-backlog`.
- `version_conflict`: only the merge update above can get this (another writer changed the note after Influx read it). Influx re-reads and merges once more; a second conflict is logged and the item skipped. If the merged richer body is `content_too_large`, the merge falls back to the existing body; if that is too large as well, the outcome is `content_too_large_skipped` and the note is untouched.
- `content_too_large`: drop `## Full Text` and retry. On a second failure, create-path writes are skipped; repair-path writes retry with Tier 1 only and `influx:repair-needed`.
- Any other status (e.g. an undocumented `error` envelope): the response body's `reason` / `detail` / `error` / `message` field is captured into `WriteResult.detail` and a `WARNING`-level log is emitted with `lithos_status`, `source_url`, and `detail` so the failure is diagnosable from logs.

### 10.5 LCMA Hooks

After successful writes, Influx:

1. Calls `lithos_retrieve` with a query composed from title plus up to three contribution bullets.
2. Upserts `related_to` edges for retrieved notes whose score meets `thresholds.lcma_edge_score`. The edge runs from the written note's id to the result's `id`; its evidence carries the call's `receipt_id`. `LithosClient.edge_upsert` refuses an edge with an empty `from_id` or `to_id` before calling Lithos.
3. Resolves Tier 3 `builds_on` entries that contain `arXiv:<id>` through `lithos_cache_lookup`.
4. Upserts `builds_on` edges only when the resolved source URL matches exactly.

Unknown LCMA tools are treated as deployment errors and latch degraded readiness.

---

## 11. Repair Sweep

Scheduled and manual runs begin with a repair sweep. Backfills skip repair.

The sweep lists `influx:repair-needed` notes for the profile and attempts stage-specific recovery based on tags and archive state. It can retry archive/text extraction, Tier 2 full text, and Tier 3 deep extraction paths.

Failure behavior:

- Terminal Lithos write failure aborts the run and latches degraded readiness.
- Chronic `content_too_large` on repair leaves the existing note untouched and continues to the next candidate.
- Successful sweep clears the repair-write readiness latch.

### 11.1 Per-stage cap and self-repair

Tier 2 and Tier 3 hook failures are partitioned into transient (HTTP, transport, resolve, archive_read, etc.) and counted (model output `parse` / `validate` failures). Counted failures advance a per-stage attempt counter persisted in a `## Repair` section in the note body:

```
## Repair
- tier2_attempts: 0
- tier2_last_stage: ""
- tier2_last_error: ""
- tier3_attempts: 2
- tier3_last_stage: "validate"
- tier3_last_error: "schema mismatch"
```

When `tier{N}_attempts` reaches the cap (currently 3), `influx:tier{N}-terminal` is added to the note's tags and that stage is skipped on subsequent sweeps. Transient failures never advance the counter, so flaky network conditions do not burn the cap.

#### Tier 3 list overflow is truncated, not counted (issue #288)

`Tier3Extraction` bounds its list fields — `claims`, `datasets` and `builds_on` at 30 items, `open_questions` and `potential_connections` at 10. Exceeding a bound used to fail validation and discard the **entire** extraction, which made it a counted `validate` failure: three overflows applied `influx:tier3-terminal` and the deep extraction was lost permanently, with no `influx:repair-needed` left behind to signal it.

That was the only way Tier 3 validation ever failed in production. All four recorded `tier3_last_stage: "validate"` notes were length overflows — `builds_on` at 79, `datasets` at 35, `builds_on` at 32, `claims` at 31 — and none was a genuine schema violation. One note (`9eee59f3`) exhausted its attempts and lost a well-formed extraction over five surplus dataset names.

Over-length lists are now **truncated to the cap on ingest**, keeping the leading items. The constant-derived reminder appended to the Tier-3 prompt states the limit for all five capped fields and instructs the model to order every one of them most-important-first, so the discarded tail is the cheapest part to drop; before #288 only `datasets` and `builds_on` were asked to come back ordered, while all five were bounded. Truncation is logged at INFO with the field name and the number of items dropped, so the loss stays observable. This follows the precedent already set for element *content*, which has always been truncated to 500 characters rather than rejected.

The cap applies to every sequence type Pydantic coerces into `list[str]`, not only inputs that already arrive as a list. Model responses are always JSON arrays, but normalising means a direct Python caller passing a tuple gets truncation rather than the `max_length` rejection the change exists to remove. Strings, bytes and mappings still fall through to Pydantic, so malformed input remains a `ValidationError` rather than a `TypeError` escaping the `LCMAError`-only callers.

Raising the cap is not an alternative: it has been raised twice (#81 took it 10 → 30, #186 did the same for `claims`) and the largest observed overflow since is 79, against a prompt that already states the limit. Model compliance here is approximate and non-deterministic — three of the four overflows above returned a conforming list on a later attempt for the same paper and prompt.

`claims` retains `min_length=1`. An empty extraction is a real failure and still rejects; truncation can never empty a non-empty list, so that bound stays meaningful. The declared `max_length` bounds are retained as post-conditions on the truncation step rather than as live rejection paths.

#### Stage-scoped counting on archive

Most discriminators classify the same way everywhere. Six do not — `unsupported_source`, `http_401`, `http_403`, `http_404`, `http_410`, and `blocked` are **counted for the archive stage only**. All six share one property: retrying returns the same answer forever. Three more go terminal on their first failure without counting; see *Policy short-circuits* below.

The archive-download hook raises it when no registered adapter owns the note, i.e. `repair_hooks._reacquirer_for_note` returns `None`. That is not a failed attempt but the absence of a code path, so retrying cannot change it — only shipping a resolver can. Left transient, such a note was re-selected and rewritten on every sweep indefinitely (observed in production at v108 after 36 days, with `archive_attempts` still 0), which pinned `updated_at` to "now" and dominated retrieval ranking.

Counted, it converges: `archive_attempts` reaches the cap, `influx:archive-terminal` is applied, the archive clearing condition is waived (§5.3), `influx:repair-needed` is cleared, and the note leaves the sweep set. **`influx:archive-missing` is retained** — it remains factually true that no archive is stored.

Dispatch resolves ownership by source-tag family (`arxiv`; `rss` / `blog` / `rss-<feed>`) **and** by durable identity markers on the note — an `rss-` id, or a `feed-slug:` tag plus a doc-level `source_url`. The identity fallback exists precisely because this failure is now permanent: dispatching on the tag alone would terminalise notes `archive_download_identity` could actually resolve.

Text extraction keeps classifying `unsupported_source` as transient. It has its own terminal path (`repair._terminate_unsupported_text_source` applies `influx:text-terminal` directly rather than through a counter), and counting it globally would double-handle that.

##### Permanent HTTP statuses (issue #282)

The archive hook used to flatten every `HTTP <code> for …` failure to a bare `http`, discarding the `ArchiveResult.failure_kind` the archive layer had just computed. A paywalled URL was therefore indistinguishable from a recoverable 503: `archive_attempts` never left 0, so the cap was unreachable and the note was rewritten by every sweep (observed in production at v43, gaining two versions per day). The hook now passes the archive layer's own kind straight through — which also keeps it policy-aware, since a 403 under a `blocked` policy is already collapsed to `blocked` upstream.

The partition is by permanence, not by severity:

| Counted (archive stage) | Transient |
|---|---|
| `http_401` — paywall answering 401 (wsj.com) | `http_429`, `rate_limited` — temporary by definition |
| `http_403` — paywall / hard refusal | `http_5xx` — server-side, recovers |
| `http_404` — no such resource | `http_4xx` — catch-all, holds retryable 408 / 425 |
| `http_410` — deliberately withdrawn | `network`, `timeout`, `dns`, `write` |
| `blocked` — operator-declared refusal | |

`http_401` and `http_410` are split out of the `http_4xx` catch-all specifically so they can be counted without dragging their retryable neighbours along. `http_401` was added after a WSJ note reached v77 on staging: its paywall answers 401 rather than 403, and the catch-all kept it transient.

**`blocked` is a backstop, not the primary path.** A note acquired while its domain already carried a `blocked` policy is stamped `influx:archive-terminal` at acquisition (§6.1), and `select_stages` then excludes it from archive retry entirely — it never reaches the counter. Counting `blocked` covers the notes that *do* reach the sweep without that tag:

- notes acquired **before** the operator added the domain to `[storage.archive_policy] blocked`, which carry `influx:archive-missing` + `influx:repair-needed` and would otherwise retry the newly-doomed path forever;
- notes re-armed per the re-arming section below;
- hand-edited or legacy notes predating the acquisition-time stamp.

The two mechanisms are complementary: acquisition-time terminalisation avoids the retries entirely when the policy is known up front, and the cap converges the notes that predate it. The consequence of the acquisition-time stamp is that removing a domain from the blocked list does **not** automatically re-attempt already-terminalised notes; they need re-arming.

##### Policy short-circuits go terminal at once

`unsupported`, `missing_by_policy` and `non_html_source` are returned by the archive layer **before any download**, from the operator's archive policy (`unsupported`, `skip`) or the URL's shape. For the archive stage, `classify_failure` returns `terminal` for them rather than `counted`: the sweep adds `influx:archive-terminal` on the first failure, leaves `archive_attempts` unchanged, and logs an `archive_terminal_flip`.

Acquisition already stamps these kinds terminal (§6.1), so only notes acquired before the policy reach the sweep with one. Counting them would retry an answer decided without a download, and while they were transient they were rewritten unchanged by every sweep: an openai.com note acquired before the `unsupported` policy reached v179 on staging. Every rewrite bumps the note's Lithos version, which re-runs Lithos's typed-edge inference on it.

`blocked` keeps the counted path, because the download is still attempted and a domain can lift its block.

The sweep does not add the kind's policy tag (`influx:archive-unsupported` …) the way acquisition does: `merge_tags` treats those tags as external and keeps them only from the note's existing tags. The kind is on the flip's log record.

##### Text clearing under an unreachable archive

Counting the failure is necessary but not sufficient. A note that reaches `influx:archive-terminal` while holding `text:abstract-only` **without** `influx:text-terminal` cannot satisfy the §5.3 text condition, and cannot ever come to: `text:abstract-only` is upgraded only by `apply_abstract_only_reextraction`, which the sweep runs solely when an archive path is stored, and that same hook is the only thing that applies `influx:text-terminal`. Both escapes require the archive that is now permanently unavailable.

So `compute_clearing` treats an archive-terminal note with no stored path as waiving the text condition, on the same principle as the other terminal waivers: only a claim about *stage reachability* may waive a repair condition. Notes released this way keep both `influx:archive-missing` and `text:abstract-only`, so the shortfall stays visible.

The notes released by the `unsupported_source` fix above did not hit this, because their unsupported source had already terminalised the text stage too.

**Operational consequence:** adding a resolver no longer recovers already-terminalised notes automatically. They must be re-armed — see below.

#### Stage-scoped counting on Tier 2

Tier 2 counts two discriminators that are transient elsewhere: `min_length` (the extracted text is shorter than `[extraction] min_html_chars`) and `extract` (the extractor returned nothing). The sweep re-runs Tier 2 only from the note's **stored archive**, a file that doesn't change, so extracting it again gives the same result. Counted, the note reaches `influx:tier2-terminal` after three sweeps, the full-text condition is waived (§5.3), and it leaves the sweep.

Left transient, a forum post whose archive extracts to 550 characters was rewritten by every sweep, twice a day, in production. `archive_read` stays transient, since a file-system error can clear. The text stage raises the same two discriminators on a live fetch and keeps classifying them transient; it has its own fallback to `text:abstract-only`.

#### Re-arming a terminal stage

**The persisted counter is authoritative, not the tag.** Two different mechanisms read the terminal state, and a re-arm has to satisfy both:

| State | Read by | Effect |
| ----- | ------- | ------ |
| `tier{N}_attempts >= cap` in `## Repair` | `Cascade.enrich` | Skips the extractor and **re-emits** `influx:tier{N}-terminal` |
| `influx:tier{N}-terminal` tag | `select_stages` | Excludes the stage from the sweep pass |
| `influx:tier{N}-terminal` tag | `compute_clearing` (§5.3) | Waives that stage's clearing condition, so `influx:repair-needed` is dropped |

Re-arming Tier 2 or Tier 3 therefore takes **three** edits, all required:

1. **Reset `tier{N}_attempts` below the cap** in the `## Repair` section. Reset only the stage you are re-arming — the other stages' counters and error history are still wanted.
2. **Remove the `influx:tier{N}-terminal` tag.**
3. **Re-add `influx:repair-needed`.**

Omitting (1) is the trap: the sweep selects the note, `Cascade.enrich` sees the capped counter, skips the extractor without attempting recovery, re-applies the terminal tag, and the §5.3 waiver drops `influx:repair-needed` again. The note returns to its terminal state having tried nothing. Omitting (3) is equally silent — sweeps only ever select notes carrying `influx:repair-needed`, so the note is never visited at all.

Two stage-specific notes:

- **`influx:archive-terminal`** — removing the tag and re-adding `influx:repair-needed` does permit one download attempt, because the archive cap is enforced at failure-recording time rather than before the attempt. But a counter left at the cap re-terminates on the first counted failure, so reset `archive_attempts` too for a genuine clean slate.
- **`influx:text-terminal`** — has no counter, so only steps (2) and (3) apply. `audit_invalid_source.reconstruct_tags` is the reference implementation: it drops `influx:text-terminal` **and** re-adds `influx:repair-needed` for exactly this reason.

Sweep candidate selection is profile-qualified: the query filters on `influx:repair-needed` **and** `profile:<profile>`. A note that has lost its `profile:*` tag is unreachable by any sweep regardless of its repair tags.

See `docs/operations/runbook.md` §6 for the per-tag operator table.

---

## 12. Notifications

Influx can fan out notifications after scheduled and manual runs. Backfills do not emit notifications.

Notification configuration:

- `timeout_seconds` applies to every outbound notification call.
- `[[notifications.webhooks]]` defines typed sinks with:
  - `name`
  - `type`
  - `url`
  - `enabled`
  - `notify_on` (`scheduled`, `manual`, `backfill`, `inbox`; webhooks opt in to inbox-run notifications by listing `inbox`)
  - `event_mode`
  - optional `min_score`
  - optional `auth_token_env`
  - target-specific fields such as `context`, `deliver`, `wake_mode`, `channel`, and `sender_name`
- `notifications.webhook_url` remains as a legacy compatibility path. When set and `notifications.webhooks` is empty, Influx sends one `generic_digest` notification to that URL.

Supported types:

- `generic_digest`
- `agent_zero_message_async`
- `agent_zero_notification_create`
- `agent_zero_rfc_message`
- `openclaw_agent`

Supported event modes:

- `digest`: one notification per run
- `article`: one notification per ingested article that meets `min_score`

`generic_digest` payloads:

- Zero-ingest run: quiet digest with message and stats.
- Non-zero run: includes `highlights`, `all_ingested`, and `stats.high_relevance`.

Highlights are items with `score >= thresholds.notify_immediate`.

Typed target behavior:

- `agent_zero_message_async` sends `{"text", "context"}`.
- `agent_zero_notification_create` sends one toast-style payload per matching article.
- `agent_zero_rfc_message` sends `{"rfc_input", "hash"}` to Agent Zero's `/api/rfc` endpoint. The RFC input names a helper module and function plus keyword arguments `text` and `context`. The shared secret is loaded from `rfc_password_env`.
- `openclaw_agent` sends `{"message", "name", "deliver"}` and includes `wakeMode` and `channel` when configured.

Bearer-token auth is supported via `auth_token_env`; missing tokens cause the sink to be skipped with a warning. `agent_zero_rfc_message` uses `rfc_password_env` instead of bearer auth. Agent Zero's direct HTTP endpoints remain session-authenticated when Agent Zero login is enabled, so `agent_zero_rfc_message` is the preferred service-to-service integration path for that deployment shape.

Delivery uses the guarded POST client. Only HTTP `2xx` responses count as successful delivery; redirects such as `302 /login` are logged as failures. Empty legacy webhook URLs are a no-op. Delivery failures are logged and do not fail the run.

---

## 13. Observability

### 13.1 Readiness

`ProbeLoop` checks:

- Lithos SSE endpoint reachability by opening an SSE HTTP connection.
- Presence of configured provider API-key environment variables.

`/ready` and `/status` read cached probe state and do not perform fresh probes.

Readiness is degraded when:

- Lithos probe fails.
- Required provider credentials are missing.
- Cached probes are stale.
- Repair sweep terminal write failure is latched.
- LCMA unknown-tool failure is latched.

When the Lithos probe has been ``degraded`` for **3 consecutive cycles** (default; see `ProbeLoop.lithos_circuit_open`), `RunService.execute()` short-circuits — the run is recorded as ``status="skipped", error="lithos_unhealthy"`` in the run ledger, the `influx_runs_skipped_total{profile, reason="lithos_unhealthy"}` metric ticks, and no source-fetch / LLM-filter / write work is performed.  The breaker closes automatically on the first ``ok`` probe; subsequent runs proceed normally.  This prevents an extended Lithos outage from burning LLM tokens against a write path that will fail (#40).  The parallel LCMA-tools probe (#69) drives a sibling `lcma_tools_unavailable` gate with the same skip semantics.

Run-ledger entries carry a structured `degraded_reasons` field listing why a completed run was marked `degraded=True`.  The values are:

- `"source_acquisition"` — at least one source-fetch failure was swallowed during the run (issue #20).
- `"ingestion_stall"` — this and the immediately prior scheduled run for the same profile both saw `ingested == 0` despite `sources_checked > 0` (issue #36).  Typical causes: every candidate hit `slug_collision`/`duplicate`, all writes were cache-merge with no new content, or upstream sources started returning content the profile no longer accepts.  Backfills are excluded from this check (their ingest pattern is fundamentally different — they legitimately ingest 0 when every candidate is a cache hit).
- `"fetch_stall"` — this and the immediately prior scheduled run for the same profile both saw `fetched_total == 0` (no source returned any items at all), AND the profile has historically seen `sources_checked > 0` within the recent ledger window (issue #50).  Typical cause: an upstream feed shape change or outage leaving the fetch path empty (a narrow arXiv `lookback_days` no longer empties it, see §6.1).  The historical ratchet silences brand-new profiles and profiles that genuinely never receive items.  Backfills are excluded.
- `"filter_stall"` — this and the immediately prior scheduled run for the same profile both saw `fetched_total > 0 AND sources_checked == 0` (sources fetched normally but no candidate reached ingest), AND the profile has historically seen `sources_checked > 0` within the recent ledger window (issue #85).  Either the LLM filter rejected every candidate (profile description drift, filter prompt regression, or `min_score_in_results` set too high), or the pre-acquire dedup skipped every candidate it accepted as already stored.  The second is routine on arXiv's no-release days, when the last release is fetched again (#327); the run's `pre-acquire dedup completed … hits_skipped=N` log line tells the two apart.  Mutually exclusive with `fetch_stall` (different `fetched_total` conditions) and with `ingestion_stall` (different `sources_checked` conditions).  Requires `filter_errors_total == 0` so a scorer execution failure produces `filter_error` rather than this.  Backfills are excluded.
- `"filter_error"` — the LLM filter scorer raised `FilterScorerError` at least once during this run (issue #85, follow-up to PR review).  This is a single-run signal — no consecutive-runs gate, no historical ratchet, and not gated on `kind=scheduled` — because a scorer execution failure (transport, parse, or provider error) is point-in-time and immediately actionable on any run kind.  Operator triage should look at provider configuration, model availability, and recent prompt/response schema changes — NOT at the profile description, filter prompt, or `min_score_in_results`.  Mutually exclusive with `filter_stall` (which describes a clean scorer run that rejected everything); when both shapes apply on a run, `filter_error` wins because the scorer-failure diagnosis is more specific.  May co-occur with `ingestion_stall`, `fetch_stall`, or `source_acquisition`.
- `"source_cooldown_skip"` — an arXiv fetch was skipped on purpose after repeated 429 bursts (issue #146; `resilience.arxiv_429_cooldown_threshold` / `arxiv_429_cooldown_seconds`).  Distinct from `source_acquisition`, which means a fetch was tried and failed; both can occur in one run.
- `"dedup_cache_lookup"` — `lithos_cache_lookup` failed for at least one candidate (issue #234).  Those candidates are skipped before acquisition and re-checked on the next run.  The failed call is Influx to Lithos, so triage starts with Lithos health, not the feed.
- `"archive_acquisition"` — at least one accepted item was ingested with `influx:archive-missing` because its archive download failed (issue #149 splits the count into blocked, rate-limited and skipped-by-policy).
- `"invalid_note_state"` — at least one write ended in `invalid_input`, `version_conflict`, `slug_collision`, `content_too_large` or `content_too_large_skipped`.  `duplicate` is excluded: it is the expected steady state of scheduled re-runs.
- `"invalid_url_stall"` — the feed returned items but every entry link was rejected as malformed, so nothing reached the filter (issue #131).
- `"invalid_url_rejections"` — at least 10 entry links were rejected in one run while some items still reached the filter (issue #177).  Suppressed when `invalid_url_stall` applies.

Multiple reasons can apply to a single run, but the three stall reasons (`ingestion_stall`, `fetch_stall`, `filter_stall`) are mutually exclusive on any single run.  `filter_error` is mutually exclusive with `filter_stall` (same shape, different cause) but orthogonal to the rest.  `influx_ingestion_stall_runs_total{profile, reason}` ticks once per stall-flagged run, split by reason so dashboards can alert on each signal independently; `filter_error` and `invalid_url_stall` tick it too.

Severity follows from the reason list.  `source_acquisition`, `source_cooldown_skip`, `archive_acquisition` and `invalid_url_rejections` are `expected_lossy`.  Any of `ingestion_stall`, `fetch_stall`, `filter_stall`, `filter_error`, `dedup_cache_lookup`, `invalid_note_state` or `invalid_url_stall` makes the run `unexpected_failure`.  The rules, severity sets and per-reason operator guidance live in `src/influx/run_assessment.py`; the three history-dependent stall reasons are detected by `RunLedger`.

### 13.2 Telemetry

When telemetry is enabled (`INFLUX_OTEL_ENABLED=true`), Influx exports OTEL traces and metrics. Both signals share the same toggle, the same OTLP endpoint configuration (`OTEL_EXPORTER_OTLP_ENDPOINT`), and the same resource attributes (`service.name=<OTEL_SERVICE_NAME, default influx>`, `deployment.environment=<INFLUX_ENVIRONMENT>`). These environment variables are the only control: the `[telemetry]` TOML section is validated by the config model but `telemetry.py` never reads it when wiring exporters.

Spans are emitted for run, source fetch, archive download, enrichment, Lithos write, and Lithos retrieve operations.

Metric instruments cover run lifecycle, the source funnel, write outcomes, and failure modes. Label values are bounded by construction — per-item identifiers (`run_id`, `note_id`, `arxiv_id`, `source_url`, `title`) are never used as labels.

| Instrument | Type | Labels |
|---|---|---|
| `influx_run_starts_total` | Counter | `profile`, `run_type` |
| `influx_run_completions_total` | Counter | `profile`, `run_type`, `outcome` (`success` \| `degraded` \| `failure` \| `skipped`), `severity` (`success` \| `expected_lossy` \| `unexpected_failure` \| `not_applicable`) |
| `influx_run_duration_seconds` | Histogram (s) | `profile`, `run_type` |
| `influx_active_runs` | UpDownCounter | `profile` |
| `influx_source_candidates_fetched_total` | Counter | `profile`, `source` |
| `influx_articles_filtered_total` | Counter | `profile`, `decision` (`pass` \| `drop`) |
| `influx_articles_inspected_total` | Counter | `profile`, `source` |
| `influx_cache_hits_total` | Counter | `profile`, `source` |
| `influx_lithos_writes_total` | Counter | `profile`, `source`, `status` |
| `influx_repair_candidates_total` | Counter | `profile`, `kind` (`archive` \| `text_extraction` \| `tier2` \| `tier3`) |
| `influx_llm_validation_failures_total` | Counter | `profile`, `tier` (`1` \| `3`) |
| `influx_archive_missing_total` | Counter | `profile`, `source` |
| `influx_source_acquisition_errors_total` | Counter | `profile`, `source`, `kind` |
| `influx_slug_collision_dedup_recovery_total` | Counter | _(no labels)_ |
| `influx_slug_collision_reclaimed_total` | Counter | _(no labels)_ |
| `influx_slug_collision_unresolved_total` | Counter | `profile`, `source` |
| `influx_runs_skipped_total` | Counter | `profile`, `reason` |
| `influx_ingestion_stall_runs_total` | Counter | `profile`, `reason` (`ingestion_stall` \| `fetch_stall` \| `filter_stall` \| `filter_error`) |

When `OTEL_EXPORTER_OTLP_ENDPOINT` is set the OTLP HTTP exporter is used. With `INFLUX_OTEL_CONSOLE_FALLBACK=true` and no endpoint configured, both spans and metrics are written to stdout for local development.

OTEL log export remains stdout-only in this revision; structured-log OTEL export is tracked separately.

### 13.3 Logging

Influx logs to stdout/stderr through Python logging. By default logs are single-line JSON objects using the same core field names as Lithos:

- `timestamp`
- `level`
- `logger`
- `message`

Caller-provided `extra` fields are preserved, including OTEL trace-correlation fields when present. Set `INFLUX_LOG_FORMAT=text` for local plain-text logs. `INFLUX_LOG_LEVEL` controls verbosity.

### 13.4 Rejection Rate Logging

Filter result tags are recorded per profile. At run completion Influx records rejection-rate data through the configured Lithos client path.

---

## 14. Security and Network Guardrails

### 14.1 Outbound HTTP

Guarded fetch and guarded JSON POST paths enforce:

- `http` and `https` schemes only.
- DNS resolution and private-IP blocking unless `security.allow_private_ips = true`.
- Streaming response-size limits.
- Configured timeouts.
- Content-type family checks for downloads where applicable.
- No redirect following in guarded POST.

### 14.2 Admin Bind Guard

The service refuses to bind the admin API to a non-loopback host unless:

```toml
[security]
allow_remote_admin = true
```

---

## 15. Development and Verification

Primary checks:

```bash
uv run ruff check .
uv run ruff format --check .
uv run pyright src/
uv run pytest tests/ -q
```

Current implementation verification at the time of this specification:

- Ruff lint: passing
- Ruff format check: passing
- Pyright: passing
- Pytest: `1373 passed`

Known warnings in the suite:

- `websockets.legacy` deprecation from dependencies.
- One `AsyncMock` runtime warning in telemetry wiring tests.

---

## 16. Current Constraints

1. Model providers must expose an OpenAI-compatible chat completions API.
2. Only Lithos SSE transport is supported.
3. The scheduler/coordinator are in-process and not safe for multi-process active/active deployment.
4. Admin API authentication is not implemented; bind policy is the safety boundary.
5. The repair system relies on note tags and Lithos state rather than a separate Influx database.
6. Archive retention is configured but no retention-pruning worker is implemented in the current code.
7. RSS filtering requires a configured `models.filter` slot and provider; failed RSS filter batches are skipped.
8. Source archives and Lithos notes can diverge when archive download fails; repair tags mark those notes for later recovery.
9. All profiles share a single global cron expression. Within a tick they run sequentially in declared order, separated by `schedule.inter_profile_gap_seconds`, with an initial random jitter of `[0, schedule.initial_jitter_seconds]`. True per-profile cadence (different cron expressions per profile) is not yet supported; tracked separately under issue #90.

## 17. Inbox (Manual Submission)

Opt-in pathway for external agents to submit candidate URLs into the existing ingestion pipeline. Design source of truth: `docs/plans/inbox.md`. Default-off — with `[inbox]` absent or `enabled = false`, no inbox-tick job is registered and behaviour is unchanged.

### 17.1 Submission

A submitter creates a Lithos task tagged `influx:inbox` (via `lithos_task_create`) with metadata `{kind: "url", url, submitted_by, optional title/summary/source_tag/force/tier}`. The `scripts/influx-inbox-submit.py` helper builds and creates this task (URL-only in v1; a public PDF URL works; `--force` / `--tier full` set the overrides). No HTTP intake endpoint and no Profile selection — multi-profile fan-out is the model.

Two opt-in overrides (ADR 0002), both off by default: `force: true` writes an item that clears no Profile anyway, hosted on the top-scoring Profile (ties → config order; nothing scored → the first Profile whose filter call worked, at score 0), tagged `influx:forced`, with a `Forced by submitter …` Profile Relevance reason; `tier: "full"` lowers that dispatch's `relevance` / `full_text` / `deep_extract` gates to the item's score (never `notify_immediate`), and acquires an arXiv abs/pdf/html URL like a scheduled arXiv item (export-API title + abstract, PDF archived under the inbox subtree, `extract_arxiv_text` HTML → PDF cascade, `arxiv-id:` and `text:*` tags) looked up by its canonical abs URL. Neither applies to an existing note or bypasses the filter-unavailable deferral; `tier` alone does not prevent filtering. Any other value completes the task terminally with `invalid_override`.

### 17.2 InboxTick

A dedicated scheduler job (`influx-inbox-tick`, cadence `[inbox] poll_cron`) runs the tick when `enabled`. Each tick: lists open InboxTasks (capped at `max_items_per_tick`), claims each (aspect `ingest`, `agent_id`), and per item: acquires the URL once into `archive_root/inbox/YYYY/MM/<url_hash>`, scores it against every enabled Profile, and dispatches a real single-Profile `RunKind.INBOX` Run for each Profile that clears its `relevance` threshold. The first dispatch creates the canonical note; the rest merge their `## Profile Relevance` entry into it. The tick is not a Run — it never writes a ledger entry for itself; each per-(item, Profile) dispatch is an ordinary single-Profile Run with `kind="inbox"`.

Each dispatch holds the per-Profile coordinator lock, so an inbox Run never overlaps a scheduled/manual/backfill Run for the same Profile. A busy Profile is skipped for the tick; if every clearing Profile is busy the task is left un-completed for a later tick. A per-Profile filter or dispatch failure is isolated and reported in the outcome; it does not sink the item. When *every* candidate Profile's filter call fails, however, the item has no verdict and is **not** completed as filtered-out (#292): the tick records the attempt in the task's `inbox_retry` metadata, releases its claim, and skips the task until an exponential backoff (`[inbox] filter_unavailable_backoff_minutes` doubling to `…_backoff_max_minutes`) has elapsed — such tasks are filtered out before the per-tick slice and reported as `awaiting_retry`. After `filter_unavailable_max_retries` deferrals it completes with `error: filter_unavailable after N attempt(s) (…)` so the submitter can resubmit (`docs/plans/inbox.md` §5.7).

### 17.3 Cache-hit replay

A resubmitted URL is detected by `lithos_cache_lookup`; the tick reads the existing note and re-scores only the complement — enabled Profiles minus those already in `## Profile Relevance` minus operator-suppressed (`influx:rejected:<profile>`). This is also how a Profile skipped on an earlier tick (e.g. busy) is eventually ingested. There is no persisted filter-rejection memory: a previously below-threshold Profile is re-scored on resubmission. Cache-hit replay is best-effort — a read/parse failure falls back to replaying all Profiles (the write merge dedupes).

### 17.4 Outcomes and observability

Each task is completed with a free-text outcome (`ingested into N profile(s): …`, `cache_hit: …`, `filtered out: top score K …`, partial `… ; X profile_busy / X filter failed`, terminal `error: filter_unavailable after N attempt(s) (…)`; with overrides a `; forced: <profile> (score K below threshold T)` (plus ` not ingested` when that Run wrote nothing) and `; tier full achieved: full|full_text|summary` suffix) and a structured `inbox_result` (`per_profile` scores/ingested/run_id — a forced host's entry adds `forced: true` — `source_url`, `archive_path`, `cache_hit`, `processing_time_ms` — present on the ingested, cache-hit, and filtered-out payloads — `note_id` (the canonical note written, or the existing note on a cache hit; `null` when there is none; on every payload written after the cache lookup, `filter_unavailable` included, and absent when the item stopped before it) and, only when the task carried an override, `override: {force_requested, forced, forced_profile, tier_requested, tier_achieved}`). Metrics: `influx_inbox_tick_started_total`; `influx_inbox_tasks_listed_total` (the full open backlog returned by `task_list` each tick; being a monotonic counter, compare per-tick *deltas* against `influx_inbox_tasks_claimed_total` — e.g. `increase(listed[w]) − increase(claimed[w])` over a window `w` — for queue pressure, not raw totals); `influx_inbox_tasks_claimed_total` (the per-tick processed slice, capped by `max_items_per_tick`); `influx_inbox_items_processed_total{outcome}` where `outcome ∈ {ingested, filtered_out, cache_hit, profile_busy_skipped, error, invalid_submission, invalid_source_tag, pdf_rejected, filter_unavailable_deferred, filter_unavailable}` (the validation trio covers validation-terminal completions; the `filter_unavailable*` pair counts items no Profile could score — deferred, or abandoned after the retry budget — so an LLM-slot outage is visible on the inbox side); and `influx_inbox_task_call_failures_total{phase}` (`list`/`claim`/`update`/`release`/`complete`) for failed Lithos task-lifecycle calls. Per-(item, Profile) Runs also carry `run_type="inbox"` on the standard run metrics. The `/status` `inbox` block (§5.2) surfaces tick state from cache; its `pending` is the open backlog from the last tick's `task_list`.

### 17.5 Submission kinds & constraints

Two submission kinds (`docs/plans/inbox.md` §3.2/§16). **`kind="url"`**: a submitted URL is fetched once and the PDF vs HTML extraction branch is chosen from the response `Content-Type` (issue #200), so a PDF served from a non-`.pdf` URL is extracted correctly; the fetched bytes are reused for both archiving and extraction (no second fetch). RSS shares the same fetch-once reuse; arXiv keeps its HTML→PDF cascade (it deliberately fetches a different representation for extraction). **`kind="pdf"`** (v2, opt-in via `[inbox] pdf_root`): a local PDF whose `local_path` resolves under `pdf_root` is read once, identified by SHA-256 of its bytes (synthetic `source_url = inbox-pdf:sha256:<hex>`, so the same bytes dedup to one note), archive-copied to `inbox-pdf/YYYY/MM/<sha256>.pdf`, and extracted via `extract_pdf` — then ingested through the same fan-out. Unsafe / absent paths complete terminally (`pdf_root_not_configured`, `path_not_in_pdf_root`, `file_missing`). The inbox-tick scheduler/coordinator is in-process (the same multi-process caveat as scheduled runs).
